# Approving each label purchase

By default the Pi still buys postage automatically. Set
`labels.purchase_mode = "approval"` when you want to approve each label
yourself.

## What happens

1. A new order is quoted: box, weight, carrier, service, and price.
2. Nothing is bought.
3. The Orders tab shows **Awaiting approval**, with **Approve**, **Reject**,
   and **Custom label**.
4. Pushover (if configured) sends the same details and a link.
5. Approving buys and prints. Rejecting buys nothing.

The approve link is single-use, signed, tied to that order and price, and
expires (`labels.approval_link_hours`, default 24). Opening the link shows
a confirm page. It does not buy postage by itself. If the rate changed,
the page shows the new price and asks again. A second tap, or approving
from both the phone and the dashboard, cannot buy two labels.

If `labels.approval_reminder_minutes` is set, one reminder is sent when an
order has waited that long.

## Pushover

Create an application at <https://pushover.net/apps/build> and put the
keys in config or the environment. Environment values win. They are never
logged.

```toml
[notify]
pushover_user_key = "your-user-key"
pushover_api_token = "your-app-token"
```

```bash
export PUSHOVER_USER_KEY=...
export PUSHOVER_API_TOKEN=...
```

The notification uses a normal high-priority message with a link. It does
not use Pushover emergency acknowledgement: acknowledging a repeating alert
is not the same as confirming a price, and the callback would need a public
URL on the Pi.

## Reaching the approve link away from home

The dashboard stays on the Pi. Do not publish it to the open internet
without authentication.

**Simplest for your own phone and laptop: Tailscale.**

1. Install Tailscale on the Pi, the laptop, and the phone. Sign in to the
   same account.
2. Keep the dashboard on localhost, or bind it to the Tailscale address.
3. Set `dashboard.approve_base_url` to the Pi's Tailscale address, for
   example `http://printpi:8765` or `http://100.x.y.z:8765`.
4. Set `dashboard.password` as well.

The phone opens the Pushover link only while Tailscale is connected. No
router port is opened.

**If you want a normal HTTPS link with no extra app: Cloudflare Tunnel
plus Cloudflare Access**, on a domain you already control such as
`engworkslab.com`.

1. Run `cloudflared` on the Pi, pointing a hostname such as
   `labels.engworkslab.com` at `http://127.0.0.1:8765`.
2. Put Cloudflare Access in front of that hostname, allowing only your
   email.
3. Set `dashboard.approve_base_url = "https://labels.engworkslab.com"`.
4. Keep `dashboard.password` set.

Access checks you before the Pi sees the request. The signed approve link
is a second check for that one order.

Do not use a public tunnel without Access, and do not rely on Pushover's
emergency callback as the purchase button.
