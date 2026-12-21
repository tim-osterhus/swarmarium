# Integrated acceptance plan · pending Core

Use only disposable self-hosted test homes and local test accounts. Run the integrated entry point with the simulation absent. Stand up the following equivalent records using Core's supported setup. The labels are test markers only. They are never application inputs for choosing a role.

| Record | Home / project | Scope |
| --- | --- | --- |
| A | First / Quartz | Reviewer may read A and record review feedback. |
| B | First / Quartz | Guest may read B and acknowledge receipt. Same project, different assignment, no sibling visibility. |
| C | Separate project / Basalt | Owner-only control. Use an additional installation if each home has a single project. |
| D | Unrelated home / Slate | Outside the workspace. Give it a similar local reference to A if supported. |

Use separate browser contexts for the owner of A/B/C, reviewer, guest and an authenticated unassigned person. Include an anonymous context. Give each assignment a unique opaque test marker in its brief. Map the labels to actual Core-generated locators at setup. Never create real participant credentials. Run each user-facing path at 1440 × 900 and 390 × 844 with keyboard and pointer. Record browser and OS versions. Narrow desktop rendering does not establish physical mobile coverage.

## Case matrix

| ID | Exercise | Expected observation |
| --- | --- | --- |
| H01 | Open the root and a copied A link anonymously. Try invalid local authentication, then sign in separately as all four test people. | No discovery before authentication. No selector or role parameter. Owner sees only permitted A/B/C. Reviewer lands on A, guest on B, unassigned person sees no records. |
| H02 | Open A as guest and B as reviewer via copied links. Request the same known synthetic records through Core's documented read operation. Try their response actions against the sibling. | Same-project isolation in both directions. No title, identifier, count, criterion, history or indirect clue about the sibling. No write. Recheck A and B through the owner. |
| H03 | Repeat read, deep link and write checks for C and D. Compare with a nonexistent disposable locator. Disconnect D and repeat. | No discovery of the other project or home, no arbitrary routing. Compare status, body shape, headers and navigation for equivalence. An unrelated outage cannot change an unauthorized result. |
| H04 | Submit the agreed reviewer feedback on A and guest acknowledgement on B. Repeat the identical request and try an outdated revision or grant generation. | Owner sees exactly the intended responses. Stale requests cannot modify current work. Verify Core's duplicate semantics and absence of worker or approval side effects. |
| H05 | Sign out with a read pending. Return an older successful response after logout, switch identity in the same browser, use Back, reload and return to a second tab. | Server rejects the old session. No prior data flashes, reappears in search, remains in storage or follows the new person. |
| H06 | Remove access with a brief open. Delay a previously authorized reply until after revocation is observed. Check every new read and write. Regrant a different assignment or role. | Home denies immediately after removal. Measure time to visible clearing against Core's bound. Late content cannot repopulate the view. Old references cannot act under the new grant. |
| H07 | Expire the session while the grant is valid, then expire the grant separately. Reauthenticate after each change. | Session renewal requires human authentication. Fresh access never extends an expired grant. No unauthorized project details in error states. |
| H08 | Lose the authorized home connection during a view and a response. Remove access before reconnecting. Also exercise sign-out without connectivity. | Clear data, show disconnection or unknown write outcome and block actions. No automatic replay or cached success. Reconnect revalidates access. Do not claim remote logout succeeded without confirmation. |
| H09 | Inspect personalized responses and actual page state in each context, including invalid or unsupported contract versions. | Fail closed. No fixture traffic or data, worker credential, unauthorized totals, private names, cross-scope URLs, hidden fields, identifiers, account, agent or model data. No action outside the grant. |

## Evidence rules

Inspect actual authorized and denied responses in memory, before any UI filtering. Check field allowlists recursively against the agreed Core examples, including nested links, pagination and errors. Inspect rendered and hidden DOM, accessible labels, browser history state, outgoing destinations, relevant caches and storage. Use the marker helper only as a supplementary check. Delay delivery of a genuine disposable response for ordering checks without fabricating authorization. Verify writes or lack of writes through the test home's own supported readback.

Keep only synthetic screenshots, redacted field names, status classes, pass/fail, elapsed invalidation time, build versions and digest receipts. Do not retain credentials, authorization headers, cookies, raw session traffic, traces with form values or account exports. Distinguish blocked, skipped, failed and passed cases. Run the original fixture suite separately if needed. Its results cannot satisfy H01–H09. Independent review and Tim's explicit decision remain separate gates.
