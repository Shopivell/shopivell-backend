# Store integrations

QuickBooks Online and Google Calendar connections are configured per store. OAuth credentials belong to the Shopivell deployment; each store owner authorizes their own external company or Google account.

## Provider configuration

Register these exact callback URLs with the provider apps:

- `https://api.shopivell.com/v1/api/integrations/oauth/quickbooks/callback`
- `https://api.shopivell.com/v1/api/integrations/oauth/google_calendar/callback`

Set these backend environment variables in Dokploy:

```env
INTUIT_CLIENT_ID=
INTUIT_CLIENT_SECRET=
INTUIT_REDIRECT_URI=https://api.shopivell.com/v1/api/integrations/oauth/quickbooks/callback
QUICKBOOKS_ENVIRONMENT=sandbox
GOOGLE_CALENDAR_CLIENT_ID=
GOOGLE_CALENDAR_CLIENT_SECRET=
GOOGLE_CALENDAR_REDIRECT_URI=https://api.shopivell.com/v1/api/integrations/oauth/google_calendar/callback
INTEGRATION_TOKEN_ENCRYPTION_KEY=
FRONTEND_URL=https://shopivell.com
```

Use `QUICKBOOKS_ENVIRONMENT=production` after Intuit has approved and enabled the app for production. Keep the client secrets and encryption key on the backend only. OAuth access and refresh tokens are encrypted before they are stored in the database. Set a stable `INTEGRATION_TOKEN_ENCRYPTION_KEY` before connecting stores; changing it later makes existing tokens unreadable.

## Available syncs

- **QuickBooks Online:** the store owner can manually send paid store orders to QuickBooks as Sales Receipts. Customers are matched/created by display name, a service item is used for the line, and Shopivell stores transaction mappings to prevent repeat syncs. A QuickBooks company needs at least one active Service item.
- **Google Calendar:** the store owner can manually create/update events for scheduled social posts on the connected account's primary calendar. Existing event mappings are retained so repeat syncs update the same event.

Both integrations are store-scoped. Connecting one store does not connect another store owned by the same Shopivell user.

## API routes

- `GET /v1/api/integrations/stores/{store_id}` — connection status
- `POST /v1/api/integrations/stores/{store_id}/{provider}/connect` — create OAuth authorization URL
- `GET /v1/api/integrations/oauth/{provider}/callback` — OAuth callback
- `DELETE /v1/api/integrations/stores/{store_id}/{provider}` — disconnect and revoke
- `POST /v1/api/integrations/stores/{store_id}/quickbooks/sync-orders` — sync paid orders
- `POST /v1/api/integrations/stores/{store_id}/google_calendar/sync-posts` — sync scheduled posts
