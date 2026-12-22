# When did parallel work pay off?

In one trial, two helpers saved the team about 24 seconds. In another, the team reached a decision first but had no accepted result. Both outcomes matter when choosing how much work to delegate.

Each task had one run per strategy. A solo lead worked alone, a second lead could choose helpers, and a third had to delegate. Each submission went through a separate review. Elapsed time includes review through the recorded decision. Worker time adds up the time spent by the lead, helpers and reviewer, including overlapping work.

## Reducing repeat work during integration

In the cold-chain exercise, a lead had previously spent a final turn rewriting material already in a checked draft. We changed the procedure so the lead could confirm the exact draft by its hash and explain why it was ready. The final recheck stayed in place.

| Strategy | Seconds to decision | Total worker seconds | Verdict |
| --- | ---: | ---: | --- |
| Solo | 176.110 | 176.110 | Passed |
| Optional delegation | 175.860 | 175.860 | Passed |
| Required delegation | 152.547 | 187.656 | Passed |

Required delegation saved 23.563 seconds of elapsed time relative to solo and used 11.546 additional worker seconds. Across the three strategies, the sum of final recheck times fell from 207.766 seconds in the earlier block to 15.672 seconds. The solutions and execution order varied, so the procedure alone cannot explain the entire difference.

## Faster assembly, rejected result

In a separate relay exercise, required delegation got a candidate to review 36.828 seconds ahead of solo. Review took 24.562 seconds longer. The candidate passed functional checks, but the reviewer found two violations of the test requirements.

| Strategy | Seconds to decision | Verdict |
| --- | ---: | --- |
| Solo | 147.891 | Passed |
| Optional delegation, no helpers selected | 163.218 | Passed |
| Required delegation | 135.625 | Changes requested |

The mandatory team used 45.2% more worker time than solo. Reporting 135.625 seconds as a successful delivery would reward a failed submission. Solo delivered the first accepted result in this trial.

## What to measure next

Track time to an accepted result, total effort and the cost of rework separately. Check when outputs were actually produced. In the relay exercise, three implementation output streams overlapped for 7.263 seconds. The three test-writing output streams had zero common overlap even though requests overlapped. These timestamps measure streamed output. Internal computation can follow a different schedule. Repeat each comparison before treating the result as a staffing rule.
