# OPS server-rendered interface

These Jinja templates render authenticated playlist pairing, reviews, Activity,
matched recordings, Settings/provider guides and local login. Keep policy and
authorization on the server; presentation controls never authorize writes.

Use compact operational headers, responsive cards, meaningful action labels and
the shared accessibility/loading behavior. Every state-changing form includes a
CSRF token. Apply uses a fresh, one-use saved review; never add typed confirmation
phrases or implement provider writes in JavaScript. See `UX_REVIEW.md` for the
design goals and `UX_IMPLEMENTATION_WORKING.md` for this update's verification.
