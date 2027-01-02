# Ask your Dot for a one-time disk recheck

This is a manual example for an operator, meaning you or an agent session you already have running on your Mac. It sends one email to your personal Dot, waits for a yes and repeats a few read-only measurements. It never cleans up or changes files.

It is separate from Hangar's [automatic email alerts](../README.md#email-alerts-to-your-dot). Hangar doesn't send this request, read the answer or run the recheck. **An automated alert never authorizes action.** Neither does this guide, which grants no access or permission to anyone.

## Before sending

Stop if any of these is missing.

- The owner explicitly agreed to this one email. Turning on alerts or agreeing to an earlier request doesn't count.
- The operator verified who the owner is and that the address and private chat belong to the owner's own Dot.
- `hangar-3-5 status` shows that free space is low now.
- The session that will do the recheck is already running and verified. Record its identifier privately. Don't start one for this.
- The request has a new, unique ID that reveals nothing about the owner or the Mac.

## Send one email

Use rounded sizes. Leave out names, paths, device details and secrets. Don't start the subject with "Hangar 3-5", so nobody mistakes the request for an automatic alert.

> **Disk recheck request EXAMPLE-01**
>
> Please show this to your owner in your private chat and take no other action.
>
> Free space is about 30 GiB. The Go build cache was last measured at about 12 GiB.
>
> May the operator recheck both once and see whether Go builds are active? This is read-only and nothing will be deleted. To agree, reply "Yes, EXAMPLE-01" in this chat within 30 minutes of when this email was sent.

The figures and ID are made up. Replace them with current ones. Verify the send time from the sent message. If you can't, stop. Never resend the email, even if delivery is uncertain.

## Check the answer

Continue only with one explicit yes that meets every condition.

- The owner gave it in the private Dot chat, after the prompt appeared.
- It names this request's ID.
- It arrived less than 30 minutes after the verified send time.
- Those 30 minutes have still not passed when the recheck starts.

Silence, an unclear answer or a late yes means no. A yes covers one recheck and can't be reused.

## Recheck once

1. Route the yes and request ID only to the recorded session. If a relay cannot verify that exact running session, stop. Never start or substitute another.
2. In that session, check the ID, answer and time limit again. Confirm that this request hasn't already been handled.
3. Mark the request handled before doing any work. If that can't be recorded, stop. If the work is then interrupted, don't replay it.
4. Confirm that Go uses its default build cache. If it doesn't, or you can't tell, stop.
5. Measure only the size of that cache, current free space and whether Go builds are active. Don't use `hangar-3-5 scan disk`, because it measures other folders and saves a new baseline.

## Report back

Return a receipt through the same private chat. Include the request ID, the time and whether the request was accepted or refused. Only an accepted request can have results. Use rounded measurements and say what was left unchanged. Report a failed measurement as unknown.

> Accepted EXAMPLE-01 at 14:10 UTC. Free space is about 29 GiB. The Go build cache is about 12 GiB. Whether Go builds are active is unknown because that check failed. No files were changed.

Check that the report arrived. If you can't confirm it, record receipt as unknown and don't send it again. The request is now finished. A new check needs fresh consent. Cleanup requires separate, direct authorization outside this procedure.
