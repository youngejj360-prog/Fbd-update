from django.contrib import admin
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
        "purchase_limit",
        "total_purchased",
        "regime",
        "is_permanent",
        "active",
        "expires_at",
        "special_event",
    )
    list_filter = ("rarity", "is_permanent", "active", "regime")
    search_fields = ("name", "description")

@admin.register(UserPack)
class UserPackAdmin(admin.ModelAdmin):
    list_display = ("player", "pack_type", "quantity")
    search_fields = ("player__discord_id", "pack_type__name")

@admin.register(MarketListing)
class MarketListingAdmin(admin.ModelAdmin):
    list_display = ("id", "seller", "ball_instance", "price", "status", "created_at", "removed_at")
    list_filter = ("status",)
    search_fields = ("seller__discord_id", "ball_instance__id")