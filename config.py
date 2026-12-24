from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    x_api_key: str = Field(min_length=1)
    business_graph_base_url: str = "https://apps.compose1.ai/business_graph/api/v1"
    worker_count: int = Field(default=5, ge=1, le=50)
    max_batch_size: int = Field(default=100, ge=1, le=100)
    call_interval_seconds: float = 1.0
    records_per_search_page: int = Field(default=50, ge=1, le=50)
    graph_guide_refresh_hours: int = Field(default=6, ge=1)
    search_provider: str = ""
    brave_api_key: str = ""
    tavily_api_key: str = ""
    exa_api_key: str = ""
    coresignal_api_key: str = ""
    pdl_api_key: str = ""
    apollo_api_key: str = ""
    litellm_api_base: str = ""
    litellm_api_key: str = ""
    litellm_extraction_model: str = "gpt-4o-mini"
