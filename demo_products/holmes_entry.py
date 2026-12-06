"""Run with the pinned HolmesGPT virtualenv's Python."""
import json
import os
import sys


def main():
    from holmes.config import Config
    from holmes.core.tools_utils.tool_executor import ToolExecutor

    # Reserve stdout for the coordinator protocol.
    output = sys.stdout
    sys.stdout = sys.stderr
    model = "anthropic/" + os.environ["SRE_DEMO_MODEL"]
    config = Config(model=model, api_base=os.environ["SRE_DEMO_MODEL_ENDPOINT"], max_steps=2)
    agent = config.create_toolcalling_llm(toolset_tag_filter=[], enable_all_toolsets_possible=False)
    agent = agent.with_executor(ToolExecutor([]))
    result = agent.call([{"role": "user", "content": sys.stdin.read()}])
    print(json.dumps({"result": result.result}), file=output)


if __name__ == "__main__":
    main()
