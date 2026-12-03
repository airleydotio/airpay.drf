import http
import json

import requests
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.urls import reverse
from django.http import Http404
from razorpay.errors import SignatureVerificationError
from rest_framework import generics, serializers
from rest_framework.generics import CreateAPIView, UpdateAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated

from airpay.models import AirPlan, AirSeller, Subscriptions
from airpay.razorpay_constants import (
    BUSINESS_CATEGORY,
    BUSINESS_SUB_CATEGORY,
    BUSINESS_TYPE,
    KYC_DOCUMENTS,
)
from airpay.serializers import (
    AirPlanSerializer,
    RazorpayRouteOnboardingDetailsSerializer,
    SubscriptionsSerializer,
)
from airpay.utils.gateway import get_gateway_backend
from airpay.utils.generic import get_cache_middleware, get_gateway
from api_views.generic import CreateUpdateAPIView, ListAPIView

from .helpers.generic import pickKeysFromDict
from .helpers.respones.response import SendResponse

CACHE_MIDDLEWARE = get_cache_middleware()


class OpenPaymentGateway(generics.ListAPIView):
    """Renders payment page; serializer_class is for schema generation only."""

    permission_classes = [AllowAny]
    serializer_class = serializers.Serializer

    def get(self, request, *args, **kwargs):
        return render(
            request,
            "payment.html",
            {
                "payment_config": {
                    "seller_id": request.query_params.get("seller_id"),
                    "plan_id": request.query_params.get("plan_id"),
                    "gateway": request.query_params.get("gateway"),
                    "buyer": request.query_params.get("buyer"),
                    "subscribe_url": reverse("airpay:subscribe"),
                },
            },
        )


class AirRazorPayOnboarding(ListAPIView, CreateUpdateAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = RazorpayRouteOnboardingDetailsSerializer
    required_fields = [
        "legal_business_name",
        "customer_facing_business_name",
        "phone_number",
        "email",
        "business_type",
        "business_category",
        "sub_business_category",
    ]
    not_allowed_fields = ["seller", "gateway", "razorpay_user_id", "status"]

    def get_queryset(self):
        return self.serializer_class.Meta.model.objects.filter(
            seller__user_id=self.request.user.pk
        )

    def get_object(self):
        try:
            return self.serializer_class.Meta.model.objects.get(
                seller__user_id=self.request.user.pk
            )
        except self.serializer_class.Meta.model.DoesNotExist:
            raise Http404("Onboarding details not found")

    def perform_create(self, serializer):
        seller, _ = AirSeller.objects.get_or_create(user_id=self.request.user.pk)
        serializer.save(seller=seller, gateway=get_gateway("razorpay"))

    def post(self, request, *args, **kwargs):
        try:
            self.check_keys()
            return super().post(request, *args, **kwargs)
        except Exception as e:
            return SendResponse(
                status_code=http.HTTPStatus.BAD_REQUEST,
                message=str(e),
                data={},
                error=True,
                success=False,
            ).send()

    @staticmethod
    def has_address_fields(request):
        """
        Check if the request data has address fields
        """
        return any(
            field in request.data and request.data.get(field)
            for field in [
                "street1",
                "street2",
                "city",
                "state",
                "country",
                "postal_code",
            ]
        )

    def patch(self, request, *args, **kwargs):
        try:
            object_ = self.get_object()
            self.check_keys(only_not_allowed=True)
            patched = super().patch(request, *args, **kwargs)
            if patched.status_code >= 400:
                return patched
            if self.has_address_fields(request):
                from .tasks import create_address

                create_address.apply_async(
                    kwargs={
                        "pk": object_.pk,
                        "_address": pickKeysFromDict(
                            request.data,
                            [
                                "street1",
                                "street2",
                                "city",
                                "state",
                                "country",
                                "postal_code",
                            ],
                        ),
                    }
                )

            if request.data.get("finalize") is True:
                object_.complete_onboarding()
            return patched
        except Http404:
            raise
        except Exception as e:
            # No bank details or gateway exception payloads in logs.
            return SendResponse(
                status_code=http.HTTPStatus.BAD_REQUEST,
                message=str(e),
                data={},
                error=True,
                success=False,
            ).send()


class ListAirPlans(CACHE_MIDDLEWARE, ListAPIView):
    serializer_class = AirPlanSerializer
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        plans = AirPlan.objects.filter(is_active=True)
        return SendResponse(
            status_code=http.HTTPStatus.OK,
            message="Plans fetched successfully",
            data=self.serializer_class(plans, many=True).data,
            error=False,
            success=True,
        ).send()


class GetSubscription(ListAPIView):
    serializer_class = SubscriptionsSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return self.serializer_class.Meta.model.objects.filter(
            buyer=self.request.user, is_deleted=False
        )

    def get(self, request, *args, **kwargs):
        subscriptions = self.get_queryset()
        return SendResponse(
            status_code=http.HTTPStatus.OK,
            message="Subscription fetched successfully",
            data=self.serializer_class(subscriptions, many=True).data,
            error=False,
            success=True,
        ).send()


# Create your views here.
class CreateSubscriptions(ListAPIView):
    serializer_class = SubscriptionsSerializer
    permission_classes = [IsAuthenticated]

    @staticmethod
    def get_admin_seller_id():
        admin_seller, _ = AirSeller.objects.get_or_create(
            defaults={
                "user__is_superuser": True,
                "user__is_staff": True,
                "is_super_admin": True,
            },
            is_super_admin=True,
        )
        return admin_seller

    def get(self, request, *args, **kwargs):
        try:
            seller_id = request.query_params.get(
                "seller_id", self.get_admin_seller_id().pk
            )
            plan_id = request.query_params.get("plan_id")
            gateway = request.query_params.get("gateway", "razorpay")
            # The buyer is the authenticated caller. The `buyer` query
            # parameter is honoured only for staff (back-office flows that
            # legitimately raise a subscription on someone else's behalf);
            # for everyone else it is ignored rather than rejected, because
            # payment.html always sends it and may send a stale value.
            buyer = request.user.pk
            if request.user.is_staff:
                buyer = request.query_params.get("buyer") or request.user.pk

            if not seller_id or not plan_id or not gateway or not buyer:
                raise Exception("Invalid request")
            AirSeller.objects.get(id=seller_id)
            if not AirPlan.objects.filter(pk=plan_id, is_active=True).exists():
                # a switched-off plan (e.g. a retired tier) is never sold, even by its id
                return SendResponse(
                    status_code=http.HTTPStatus.NOT_FOUND,
                    message="Plan not found",
                    data=None,
                    error=True,
                    success=False,
                ).send()
            subscription, created = Subscriptions.objects.get_or_create(
                seller_id=seller_id,
                plan_id=plan_id,
                gateway=get_gateway(gateway),
                buyer_id=buyer,
                is_deleted=False,
            )

            if not created and subscription.status == "cancelled":
                # update the existing cancelled subscription status to 'pending'
                subscription.status = "pending"
                subscription.order_id = None
                subscription.subscription_id = None
                subscription.payment_link = None
                subscription.payment_link_id = None
                subscription.save()
            if (
                subscription.status == "pending"
                and not subscription.order_id
                and not subscription.subscription_id
            ):
                subscription.create_order()
                subscription.create_link()
                subscription.refresh_from_db()
            return SendResponse(
                status_code=http.HTTPStatus.OK,
                message="Subscription created",
                data=self.serializer_class(subscription).data,
                error=False,
                success=True,
            ).send()
        except AirSeller.DoesNotExist:
            return SendResponse(
                status_code=http.HTTPStatus.NOT_FOUND,
                message="Seller not found",
                data=None,
                error=True,
                success=False,
            ).send()
        except Exception as e:
            print("Error creating subscription: ", e)
            return SendResponse(
                status_code=http.HTTPStatus.INTERNAL_SERVER_ERROR,
                message=str(e),
                data=None,
                error=True,
                success=False,
            ).send()


class CancelSubscription(UpdateAPIView):
    serializer_class = SubscriptionsSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Subscriptions.objects.filter(
            buyer=self.request.user, is_deleted=False
        )

    def update(self, request, *args, **kwargs):
        # Read the id from the URL (`subscription/<subscriptionId>/cancel/`)
        # and scope the lookup to the caller's own subscriptions: an id that
        # exists but belongs to someone else is a 404, exactly like one that
        # does not exist. A malformed UUID is a 404 too, not a 500.
        try:
            subscription = (
                self.get_queryset().filter(id=kwargs.get("subscriptionId")).first()
            )
        except (DjangoValidationError, ValueError):
            subscription = None
        if subscription is None:
            return SendResponse(
                status_code=http.HTTPStatus.NOT_FOUND,
                message="Subscription not found",
                data=None,
                error=True,
                success=False,
            ).send()
        try:
            subscription.cancel()
            return SendResponse(
                status_code=http.HTTPStatus.OK,
                message="Subscription cancelled",
                data=None,
                error=False,
                success=True,
            ).send()
        except Exception as e:
            return SendResponse(
                status_code=http.HTTPStatus.BAD_REQUEST,
                message="Error cancelling subscription",
                data=None,
                error=True,
                success=False,
            ).send()


class VerifySubscriptionPayment(CreateAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = SubscriptionsSerializer

    def post(self, request, *args, **kwargs):
        keys = ("razorpay_payment_id", "razorpay_subscription_id", "razorpay_signature")
        payload = {key: request.data.get(key) for key in keys}
        missing = [key for key, value in payload.items() if not isinstance(value, str) or not value.strip()]
        if missing:
            return SendResponse(status_code=400, message="Missing fields: " + ", ".join(missing),
                                data=None, error=True, success=False).send()
        subscription = Subscriptions.objects.filter(
            subscription_id=payload["razorpay_subscription_id"],
            buyer=request.user, is_deleted=False,
        ).select_related("gateway").first()
        if subscription is None:
            return SendResponse(status_code=404, message="Subscription not found",
                                data=None, error=True, success=False).send()
        if subscription.gateway.name != "razorpay":
            return SendResponse(status_code=400, message="Payment gateway mismatch",
                                data=None, error=True, success=False).send()
        # Rebuild the dictionary explicitly. Razorpay's SDK accepts a `secret`
        # override; no caller-controlled extra key may reach its verifier.
        payload["razorpay_subscription_id"] = subscription.subscription_id
        try:
            gateway = get_gateway_backend(subscription.gateway.name)
            if gateway.verify_subscription_payment(payload) is False:
                raise ValueError("Signature not verified")
        except (SignatureVerificationError, requests.exceptions.HTTPError, ValueError):
            return SendResponse(status_code=400, message="Error verifying payment",
                                data=None, error=True, success=False).send()
        if getattr(settings, "ONBOARDING_URL", None):
            return redirect(settings.ONBOARDING_URL)
        return SendResponse(status_code=202, message="Payment verified",
                            data=None, error=False, success=True).send()


@csrf_exempt
@require_GET
def get_razorpay_kyc_form_requirements(request):
    """
    View to get the KYC form requirements for the Razorpay onboarding.
    """
    business_category = request.GET.get("business_category", None)
    business_type = request.GET.get("business_type", None)

    return HttpResponse(
        status=200,
        content_type="application/json",
        content=json.dumps(
            {
                "BUSINESS_TYPE": [{"label": y, "value": x} for (x, y) in BUSINESS_TYPE],
                "BUSINESS_CATEGORY": [
                    {"label": y, "value": x} for (x, y) in BUSINESS_CATEGORY
                ],
                "SUB_BUSINESS_CATEGORY": [
                    {"label": x.replace("_", " ").capitalize(), "value": x}
                    for x in BUSINESS_SUB_CATEGORY[business_category]
                ]
                if business_category is not None
                else [],
                "REQUIRED_FIELDS": [
                    doc
                    for doc, data in KYC_DOCUMENTS.items()
                    if business_type in data["business_types"]
                ]
                if business_type is not None
                else [],
            }
        ),
    )


@csrf_exempt
@require_POST
def handle_razorpay_webhook(request):
    """
    View to handle the Razorpay webhook.
    """
    try:
        signature = request.headers["x-razorpay-signature"]
        get_gateway_backend("razorpay").process_webhook(request.body, signature)
        return HttpResponse(status=200)
    except Exception as e:
        # Log error to the console and propagate the exception
        print("Error handling Razorpay webhook: ", e)
        return HttpResponse(status=400)
