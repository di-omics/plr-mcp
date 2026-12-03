# Evaluations

`plr_mcp_eval.xml` holds 10 questions about this server's defaults and tool
schemas, each answered by driving it on the default chatterbox backend. No
agent's score is reported here yet.

Every question is answerable on the default **chatterbox** (simulation) backend,
with no hardware, no external starlab scripts, and no network. Answers are
deterministic and stable, so an eval harness can score the agent's answer
against `<answer>` by string comparison, with numbers compared by value (42 and
42.0 match).

Format (per the MCP server-building guide):

```xml
<evaluation>
  <qa_pair>
    <question>...</question>
    <answer>...</answer>
  </qa_pair>
</evaluation>
```

To run: start the server (`plr-mcp`), connect your eval harness or an MCP client
(for example the [MCP Inspector](https://github.com/modelcontextprotocol/inspector)),
and for each pair let the agent answer by calling tools, then compare to
`<answer>`. All pairs are independent and non-destructive.
