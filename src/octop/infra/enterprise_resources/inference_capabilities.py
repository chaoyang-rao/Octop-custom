"""Capability identifiers shared by the company model center and clients."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

ModelId = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=160, pattern=r"^[\w./:-]*$")
]


class InferenceCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    embedding: ModelId = ""
    image: ModelId = ""
    video: ModelId = ""
    stt: ModelId = ""
    tts: ModelId = ""
    tts_voice: ModelId = ""

    @property
    def configured(self) -> bool:
        return any((self.embedding, self.image, self.video, self.stt, self.tts))
