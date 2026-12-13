"""A short hash of everything the model is shown, except the question.

    python -m agent.fingerprint

A noise floor is the drift between two runs of the *same* prompt. The whole
claim that a 6-question gap means something rests on that word, and until now
nothing in the result files recorded which prompt a run used. Two files could
be compared as a same-prompt pair months apart, after the prompt had changed
twice, and nothing would say so. That is not a hypothetical: Session 11 lost
three findings to a run that resumed a finished file, and Session 17 found the
published noise floor and the current result files disagreeing with no way to
tell which prompt produced which.

So this fingerprints the prompt. Everything the model sees is covered:

  the prompt template        agent/prompt.py, through build_prompt
  the semantic layer         semantic/semantic_layer.yaml, rendered into it
  the schema listing         read from the database at prompt-build time
  the response schema        agent/schema.py's field descriptions, which are
                             sent as response_json_schema

A fixed placeholder stands in for the question, so the fingerprint describes
the condition rather than the question. Two runs with the same fingerprint saw
the same prompt; two with different fingerprints did not, whatever they are
named and whenever they were made.

This module deliberately does not live in agent/prompt.py. That file is frozen
between benchmark runs, and although reading it and hashing it changes nothing
the model sees, a frozen file is easier to keep frozen when nothing is added
to it.
"""

import hashlib
import json

PLACEHOLDER = "__fingerprint_probe__"


def prompt_fingerprint(layer: dict) -> str:
    """12 hex characters identifying the prompt, the layer and the schema.

    Short enough to print in a table and long enough that two different
    prompts will not collide in this project's lifetime.
    """
    from agent.prompt import build_prompt

    parts = [build_prompt(PLACEHOLDER, layer)]

    # The response schema is prompt text too: its field descriptions are sent
    # to the model as response_json_schema, which the provider builds with
    # AgentResponse.model_json_schema(). A change to a field description
    # changes what the model is asked for, so it belongs in the fingerprint.
    from agent.schema import AgentResponse

    if hasattr(AgentResponse, "model_json_schema"):
        parts.append(json.dumps(AgentResponse.model_json_schema(),
                                sort_keys=True))
    else:
        # Not a pydantic model, so fall back to the module's source. Hashing
        # the source is coarser: it changes when a comment changes, which
        # would wrongly report two runs as different conditions. It is only a
        # fallback, and it is loud about being one.
        import inspect

        from agent import schema as schema_module
        parts.append("SOURCE-FALLBACK\n" + inspect.getsource(schema_module))

    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return digest[:12]


def main() -> None:
    from agent.prompt import load_layer

    layer = load_layer()
    print(prompt_fingerprint(layer))


if __name__ == "__main__":
    main()