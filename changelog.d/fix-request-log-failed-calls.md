---
category: Fixes
---

**Failed calls show up in the request log**: non-streaming calls that end in an error (a backend error, a policy error, a client that disconnects) are now written to `request_logs` with the status the client got, and the `error` column holds the error message the client was given, for streamed calls too
  - The outbound row is only written when a request was actually sent to the backend
