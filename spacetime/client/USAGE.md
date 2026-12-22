# Native event observer

[Regenerate the bindings and build](../README.md#regenerate-and-build) first. From this client directory, a separately provisioned disposable test subscriber can follow the authorized `my_events` view. Set `SWARMARIUM_SUBSCRIBER_TOKEN` privately in its environment. Keep it out of command arguments and logs. Replace the example address and database with your verified isolated test endpoint.

```sh
node dist/cli.js --stdb-url http://127.0.0.1:3141 --stdb-db example --after-seq 0 --confirmed-reads true
```

Save the last processed cursor after handling an event. Verify actor and project before resuming. Do not infer review or acknowledgment from seeing an event.

The trace and benchmark runners are developer fixtures. They can create data and start processes. Inspect their options before running and use only disposable installations. Compare the same committed event, version and sample window. Report polling intervals, reconnects and persistent connections separately. See [case study](../../docs/case-studies/event-visibility.md).
