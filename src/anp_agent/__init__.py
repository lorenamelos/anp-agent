"""anp-agent: a LangGraph agent over the anp-mcp server."""

import logging

# A library adds no handler: the CLI, the Lambda or the caller decides where logs go.
logging.getLogger("anp_agent").addHandler(logging.NullHandler())
