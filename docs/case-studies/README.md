# Swarmarium case studies

These experiments used controlled workloads. The results describe what happened under the stated conditions. Other environments may give different results.

| Question | Finding |
| --- | --- |
| [Can a different machine finish and review work?](handoff.md) | A reviewer caught a packaging error. In a separate run, a replacement worker resumed while an expired claim stayed fenced out. |
| [Does parallel work finish sooner?](parallel-work.md) | One team saved wall time at a higher total cost. Another reached review first and failed it. |
| [How fast does another client see a change?](event-visibility.md) | Native SpacetimeDB push beat the tested PostgreSQL polling path. A same-backend comparison shows why delivery method matters. |
