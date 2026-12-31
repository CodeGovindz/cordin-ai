"""Someone asking to be invited."""

from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict

# Signing up is open to anyone, so the number of new entries (and of emails to the owner)
# is capped.
MAX_NEW_PER_DAY: Final = 50


class WaitlistEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    email: str  # lower case
    name: str = ""
    use: str = ""
    joined_at: datetime
