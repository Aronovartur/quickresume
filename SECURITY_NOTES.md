# Security Notes

This application is designed to run on **localhost only**. The following security configurations are intentionally permissive for local development but **MUST be changed before any public/network deployment**:

## ⚠️ Warnings for Production Use

1. **CSRF Protection Disabled on API**
   - `/api/job-descriptions/push/` is CSRF-exempt
   - Remove `@csrf_exempt` if exposing to the network

2. **API Keys in Plain Text**
   - OpenRouter API key stored unencrypted in database
   - Password field renders full value in HTML
   - Only safe because localhost-only

3. **Permissive Host Configuration**
   - `ALLOWED_HOSTS = ['*']` allows any hostname
   - Restrict this when deploying: `['localhost', '127.0.0.1']`

4. **Debug Mode Enabled**
   - `DEBUG = True` by default
   - Change to `False` in production

## If Deploying to Production

Before exposing this app to a network or public internet:
- Set `ALLOWED_HOSTS` to specific domains only
- Remove `@csrf_exempt` from the `/api/job-descriptions/push/` endpoint
- Encrypt sensitive settings (API keys) in the database
- Set `DEBUG = False`
- Use environment variables for secrets
- Add authentication/authorization layer

---

**Status**: ✅ Safe for localhost development
