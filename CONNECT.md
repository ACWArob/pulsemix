# Account setup

The configuration template names the credentials and settings planned for the live service. The initial release does not make authenticated requests.

1. **Garmin.** In Garmin Connect Web, open the Personal API Key page and choose **Create Key**. Accept the terms and choose an expiration. Put the key in the server's private `.env` under `GARMIN_PERSONAL_KEY`. [Garmin Personal API FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)
2. **Oura.** Sign in to Oura Cloud with an account that can use the API and create an OAuth application. Use `OURA_CLIENT_ID` and `OURA_CLIENT_SECRET` for its credentials. Register the redirect URI and grant access when the service provides its authorization flow. [Oura application portal](https://cloud.ouraring.com/oauth/applications)
3. **YouTube.** In Google Cloud Console, create a project, enable YouTube Data API v3, configure Google Auth Platform for your own account and create a **Desktop app** OAuth client. If the app uses an external testing audience, add your own Google account as a test user. Store the downloaded client JSON in a private server directory and set `GOOGLE_OAUTH_CLIENT_FILE` to its path. [YouTube OAuth documentation](https://developers.google.com/youtube/data/guides/authentication)
4. **Telegram.** Use BotFather to create your own bot, or configure the bot you already operate. Store its token as `TELEGRAM_BOT_TOKEN`, its destination as `TELEGRAM_CHAT_ID`, and the authorized user as `TELEGRAM_SENDER_ID`. [Telegram bot setup](https://core.telegram.org/bots/tutorial)
