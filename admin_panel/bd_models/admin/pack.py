from django.contrib import admin, messages
from ..models import PackType, UserPack, MarketListing


@admin.register(PackType)
class PackTypeAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "emoji",
        "rarity",
        "cost",
        "card_count",
        "daily_limit",
        "purchase_limit_enabled",
        "purchase_limit",
        "total_purchased",
        "per_user_limit_enabled",
        "per_user_limit",
        "regime",
        "is_permanent",
        "active",
        "expires_at",
        "special_event",
    )
    list_filter = ("rarity", "is_permanent", "active", "regime")
    search_fields = ("name", "description")
    actions = ("reset_purchase_counts",)

    @admin.action(description="Reset purchase counts (global stock + per-user limits)")
    def reset_purchase_counts(self, request, queryset):
        for pack in queryset:
            pack.total_purchased = 0
            pack.save(update_fields=["total_purchased"])
            UserPack.objects.filter(pack_type=pack).update(lifetime_purchased=0)
        self.message_user(
            request,
            f"Reset purchase counts for {queryset.count()} pack type(s).",
            level=messages.SUCCESS,
        )


@admin.register(UserPack)
class UserPackAdmin(admin.ModelAdmin):
    list_display = ("player", "pack_type", "quantity", "lifetime_purchased")
    search_fields = ("player__discord_id", "pack_type__name")


@admin.register(MarketListing)
class MarketListingAdmin(admin.ModelAdmin):
    list_display = ("id", "seller", "ball_instance", "price", "status", "created_at", "removed_at")
    list_filter = ("status",)
    search_fields = ("seller__discord_id", "ball_instance__id")
