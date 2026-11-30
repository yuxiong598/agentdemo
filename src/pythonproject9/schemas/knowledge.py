from pydantic import BaseModel


class KnowledgeCitation(BaseModel):
    evidence_id: str
    path: str
    section: str


class KnowledgeExcerpt(KnowledgeCitation):
    text: str
