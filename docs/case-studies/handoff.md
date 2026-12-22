# A patch moved across three machines. Did the reviewer get the right bytes?

The task was small enough to check independently. Build a tool that accepts an unchanged file and rejects a modified copy. A Windows machine opened the work order. A Linux worker claimed it and submitted the first revision. A Mac reviewer checked the result.

## The first package failed

The Windows checkout had converted line endings. Code that looked identical in the editor arrived with different bytes. The reviewer caught the discrepancy before approval.

The operator rebuilt the package directly from Git objects and kept the submitted patch unchanged. The Mac checked the corrected bytes against the recorded digest, exercised failure cases and approved the exact revision. After both Windows services restarted, the decision was still there.

A practical review rule follows. Share a retrievable artifact and its digest. If the bytes differ, investigate the transfer before approving anything. If the patch changes, submit a new revision for review.

## A separate recovery test

In a later rehearsal a synthetic allowance ran out. Another worker resumed at checkpoint 3 with a new claim. The project rejected a submission under the expired claim. While the required reviewer was offline, the job waited. After the reviewer returned, the project recorded one approval.

This tested recovery from a controlled interruption. It did not consume a real provider quota. A restart with existing data and a restore from a separate backup are different tests.

## Starting with an empty conversation

In a separate fresh-context run, the replacement on a Mac used five authorized files and six verified images from a checkpoint. A new session with a live replacement lease returned a first revision for review. Submission and independent acceptance are separate events.

## Limits

One person controlled all three machines. The reviewer used a separate identity, the operator started the review and the artifact traveled separately. These runs leave open how easily unrelated people can set up and run their own projects.
