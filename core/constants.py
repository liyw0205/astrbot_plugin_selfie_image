"""Plugin constants."""

PLUGIN_NAME = "astrbot_plugin_selfie_image"
LEGACY_PLUGIN_NAME = "astrbot_plugin_aicat"
PLUGIN_DISPLAY_NAME = "Selfie Image 生图自拍"
PLUGIN_AUTHOR = "Selfie Image"
PLUGIN_VERSION = "2.1.12"
PLUGIN_CONFIG_FILENAME = "selfie_image_config.json"
LEGACY_CONFIG_FILENAME = "aicat_config.json"

ASPECT_RATIOS = ["自动", "原比例", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"]
RESOLUTIONS = ["1K", "2K", "4K", "8K"]
NAI_DEFAULT_SIZE = "832x1216"
NAI_SIZES = (NAI_DEFAULT_SIZE, "1216x832", "1024x1024", "512x512")
IMAGE_DOWNLOAD_CONCURRENCY = 3
# Output budgets are independent of reference-upload limits. Allow large 8K
# PNGs without unbounded response reads or downstream pixel expansion.
MAX_GENERATED_IMAGE_BYTES = 512 * 1024 * 1024
MAX_GENERATED_RESPONSE_BYTES = ((MAX_GENERATED_IMAGE_BYTES + 2) // 3) * 4 + 1024 * 1024
MAX_GENERATED_IMAGE_DIMENSION = 32_768
MAX_GENERATED_IMAGE_PIXELS = 128 * 1024 * 1024
GENERATION_TIMING_STAGES = (
    "reference_fetch",
    "image_to_text",
    "prompt_audit",
    "provider_attempts",
    "provider_response_parse",
    "image_response_extract",
    "image_base64_decode",
    "result_url_download",
    "gif_composition",
    "image_validation",
    "image_cache_write",
    "image_digest",
    "output_audit",
    "delivery_receipt",
)
PROVIDER_TYPES = [
    "openai",
    "openai_chat",
    "gemini",
    "gemini_openai",
    "z_image_gitee",
    "jimeng2api",
    "grok",
    "agnes",
    "novelai",
    "hunyuan",
]
