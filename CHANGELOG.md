# Changelog

## 1.0.5

Reject an LM Studio response when the message includes a refusal, even if it also contains a valid brief and the finish reason is `stop`.

## 1.0.4

Both providers now warn on stderr when a draft introduces a measurement absent from the source note. The check recognizes `5 mins`, `5 minutes` and `5-minute` as the same duration. The warning leaves the saved JSON and exit status unchanged.

## 1.0.3

Show the loopback endpoint and LM Studio server, model loading and status commands when a local connection fails.

## 1.0.2

Show the local server and loaded-model prerequisites in CLI help and point to a saved fictional brief that can be reviewed offline.

## 1.0.1

Local LM Studio requests now bypass automatic proxy configuration. Hosted requests retain Python's usual proxy selection, and both providers continue rejecting redirects. New handler-construction checks cover the local and hosted boundaries without routing a note through a proxy.

## 1.0.0

The first versioned source release packages the reviewed operations-note CLI with a matching version command, checksums and fresh Python consumer checks. Local LM Studio and optional visitor-key GPT-5.4 produce drafts for human review. The original note stays with each saved JSON result; failed requests and saves preserve an existing result.
