from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class ConversationContext:
    active_topic: str = "general conversation"
    context_scope: str = "active_thread"
    open_threads: list[dict] = field(default_factory=list)
    turns_since_guiding_question: int = 3
    guiding_question_in_last_reply: bool = False
    last_execution_manifest: dict = field(default_factory=dict)
    active_investigation: dict = field(default_factory=dict)

    # Produce from dict for the agent's evidence workflow.
    @classmethod
    def from_dict(cls, value: dict) -> ConversationContext:
        fields = cls.__dataclass_fields__
        return cls(**{key: item for key, item in value.items() if key in fields})

    # Update the requested value.
    def update(self, text: str) -> None:
        previous_topic = self.active_topic
        current = text[:120].strip() or "general conversation"
        self.active_topic = current
        self.context_scope = "active_thread"
        if previous_topic and previous_topic != current:
            existing = {item.get("topic") for item in self.open_threads}
            if previous_topic not in existing:
                self.open_threads.append({"topic": previous_topic, "status": "paused"})
            self.open_threads = self.open_threads[-8:]
        self.turns_since_guiding_question += 1

    # Produce as dict for the agent's evidence workflow.
    def as_dict(self) -> dict:
        return asdict(self)

    def prompt_values(self) -> dict:
        """Expose conversational metadata; model-facing wording belongs to YAML."""
        return {
            "active_topic": self.active_topic,
            "context_scope": self.context_scope,
            "paused_topics": [
                item["topic"] for item in self.open_threads
                if item.get("status") == "paused" and item.get("topic")
            ],
            "guiding_question_allowed": self.turns_since_guiding_question >= 3
            and not self.guiding_question_in_last_reply,
        }

    # Produce prompt context for the agent's evidence workflow.
    def prompt_context(self) -> str:
        values = self.prompt_values()
        may_ask, paused = values["guiding_question_allowed"], values["paused_topics"]
        return (
            "[Dynamic conversation state]\n"
            f"Active topic hint: {self.active_topic}\n"
            f"Context scope: {self.context_scope}\n"
            f"Paused topic hints: {paused}\n"
            f"A guiding question is {'allowed' if may_ask else 'not preferred'} in this reply. "
            "Never ask more than one, and ask only when missing information materially blocks a useful answer."
        )

