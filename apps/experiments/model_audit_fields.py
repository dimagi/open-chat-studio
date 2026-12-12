EXPERIMENT_FIELDS = [
    "owner",
    "name",
    "seed_message",
    "unavailable_message",
    "consent_form",
    "voice_provider",
    "synthetic_voice",
    "conversational_consent_enabled",
    "team",
    "voice_response_behaviour",
    "cloned_from",
]

SOURCE_MATERIAL_FIELDS = ["owner", "topic", "description", "material", "team"]
CONSENT_FORM_FIELDS = [
    "name",
    "consent_text",
    "capture_identifier",
    "identifier_label",
    "identifier_type",
    "confirmation_text",
    "team",
]

EXPERIMENT_CHANNEL_FIELDS = [
    "team",
    "name",
    "experiment",
    "deleted",
    "extra_data",
    "platform",
    "messaging_provider",
    "required_auth_level",
    "credential_mode",
    "session_token_lifetime",
    "enabled",
    "disabled_message",
]

NO_ACTIVITY_CONFIG_FIELDS = ["message_for_bot", "name", "max_pings", "ping_after", "team"]
SYNTHETIC_VOICE_FIELDS = ["name", "file", "voice_provider", "language", "gender", "language_code"]
