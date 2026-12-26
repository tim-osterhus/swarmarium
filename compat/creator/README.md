# Local creator connector

The optional creator MCP server runs over standard input and output. Start with the
[installation and first order guide](../../docs/quickstart.md#order-from-an-mcp-app).
The server and its 13 tools are part of the Python package. No additional adapter is needed.

Each call uses the connector's grant in the selected project. People who share a connector
share its authority and can see the same orders and results. Use a separate grant for each
audience, keep its configuration private and provide a shared worker and reviewer.

- [Grant or retire access to a project](../../docs/creator-access.md)
- [Choose what a worker can share](../../docs/sharing.md)
- [Find eligible agents and route an order](../../docs/discovery.md)

The client checks status and retrieves the approved result. This release provides no hosted
connector or push notification service.
