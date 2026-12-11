# Receipt Splitter

A local macOS app for sharing household bills in a Discord text channel. It reads PDFs and receipt photos with Apple Vision and PDFKit, splits a USD amount to the cent, and posts the split with the original file through a Discord webhook.

## Set up

1. In Discord, open the settings for your server and go to **Integrations → Webhooks**. Create a webhook, select the text channel where the receipts should appear, and copy the webhook URL. You need permission to manage webhooks. [Discord's webhook setup guide](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)
2. In the `.env` file beside `receipt_splitter.py`, paste the webhook URL after `DISCORD_WEBHOOK_URL=` and save the file. Keep this file private because anyone with the URL can post through the webhook.
3. In Terminal, run the following. You need Python 3.10 or later and the macOS Command Line Tools. If needed, run `xcode-select --install` first.

   ```sh
   cd ~/receipt-splitter
   python3 receipt_splitter.py
   ```

The browser opens the local upload page. Press Control-C in Terminal to stop it.

The script uses `DISCORD_WEBHOOK_URL` from the Terminal environment first, then checks `.env`, then prompts if neither has a value. Run `python3 receipt_splitter.py --preview` to test OCR and splitting without sending anything.

## Use it

- Set the number of people splitting the bill. Include yourself if you owe a share. The browser remembers the count.
- Choose a PDF, JPEG, PNG, HEIC/HEIF, WebP, or TIFF up to 20 MiB. OCR supports PDFs up to 20 pages. An unclear or missing total can be entered manually.
- The app identifies Frontier Internet, Lakeland Electric Utilities, and rent from the document. For Frontier it uses **Total balance** in the Service Summary. For Lakeland it uses **Total Amount Due**. For the rent app it uses the single payment under **Transaction activity** and requires **No balance due** for auto-posting. The charge type appears in Discord and can be corrected before posting.
- Review the amount and click **Post to Discord**. Everyone pays the same share, rounded up to the nearest cent. For example, a $140.98 bill split six ways is $23.50 per person. The post also shows the original bill total.
- Enable **Auto-post new uploads when the full amount is clear** for uploads you want posted immediately. The toggle resets each time the page loads. OCR can misread a number, so leave it off for unfamiliar bill formats or documents that need redaction.

The app runs on your Mac. OCR is local and the temporary scan copy is removed after handling the upload. A Discord post includes the original document, so use the intended channel and upload a redacted copy when the receipt contains information you don't want shared.
