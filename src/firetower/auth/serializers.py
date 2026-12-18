from django.contrib.auth.models import User
from rest_framework import serializers

from firetower.auth.models import get_user_profile


class UserSerializer(serializers.ModelSerializer):
    """
    Basic User serializer for nested representations.

    Minimal user info for API responses: name and avatar only.
    """

    name = serializers.SerializerMethodField()
    avatar_url = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("email", "name", "avatar_url")
        read_only_fields: tuple[str, ...] = ()

    def get_name(self, obj: User) -> str:
        """Get user's full name or email as fallback"""
        return obj.get_full_name() or obj.email

    def get_avatar_url(self, obj: User) -> str | None:
        """Get avatar URL from userprofile if it exists"""
        profile = get_user_profile(obj)
        return (profile.avatar_url or None) if profile is not None else None


class UserListSerializer(UserSerializer):
    class Meta(UserSerializer.Meta):
        fields = ("email", "name", "avatar_url")
