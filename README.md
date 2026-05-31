# QuickResume

QuickResume is an AI-powered Django web application that helps candidates tailor their resumes to specific job descriptions. By leveraging the OpenRouter API, the application processes a source resume alongside a target job description and generates an optimized, tailored resume.

## ⚠️ Security Notice

**This application is designed for localhost development only.** Do not expose this application to a network or the public internet without addressing the security configurations documented in [SECURITY_NOTES.md](SECURITY_NOTES.md). Key concerns include:
- CSRF protection is disabled on the job description API
- API keys are stored in plain text
- Debug mode is enabled by default

For deployment to production or shared networks, see [SECURITY_NOTES.md](SECURITY_NOTES.md) for required changes.

---

## Prerequisites

- **Python 3.9+**
- **Brave Browser** (or Chrome) — required only if you want to use the JD Clipper extension
- **OpenRouter API Key**: An active API key from [OpenRouter](https://openrouter.ai/) is required for the AI tailoring features.
  - Get one for free at [openrouter.ai/keys](https://openrouter.ai/keys)

## Quick Start (TL;DR)

1. `python3 -m venv venv && source venv/bin/activate` (or `venv\Scripts\activate` on Windows)
2. `pip install -r requirements.txt`
3. `cp .env.example .env` — then edit `.env` and add your OpenRouter API key
4. `python manage.py migrate`
5. `python manage.py runserver 8888` — starts the server on port 8888
6. Open `http://127.0.0.1:8888/` in your browser
7. *(Optional)* Load the extension from `brave-ext/` folder to clip job postings from any webpage

## Full Setup Instructions

Follow these steps to launch the application locally.

### 1. Set Up the Virtual Environment

It is recommended to use a virtual environment to manage dependencies. From the root of the project directory (`quickresume`), create and activate a virtual environment:

```bash
# Create a virtual environment named "venv"
python3 -m venv venv

# Activate the virtual environment
# On macOS/Linux:
source venv/bin/activate
# On Windows:
# venv\Scripts\activate
```

### 2. Install Dependencies

Install the required Python packages using `pip`:

```bash
pip install -r requirements.txt
```

### 3. Configure Environment Variables

The application relies on environment variables for configuration. Create a `.env` file by copying the provided example:

```bash
cp .env.example .env
```

Open the `.env` file in your preferred text editor and fill in the required values:
- `SECRET_KEY`: A secure, random string for Django's cryptographic signing.
- `OPENROUTER_API_KEY`: Your OpenRouter API key.
- `DEBUG`: Set to `True` for development, `False` for production.

*(Optional)* You can also override the default `DB_PATH` and `MEDIA_ROOT` if needed, as shown in the `.env.example`.

### 4. Initialize the Database

Apply the Django database migrations to set up the default SQLite database:

```bash
python manage.py migrate
```

### 5. Launch the Application

Start the Django development server:

```bash
python manage.py runserver
```

*(Note: If port 8000 is occupied, you can run it on a different port, e.g., `python manage.py runserver 8888`)*

## Usage Guide

1. Open your web browser and navigate to the local server URL (typically `http://127.0.0.1:8888/`).
2. **Submit Base Material:** You will be prompted to supply your base resume and the target job description you are applying for.
3. **Configure Settings:** You can configure application-specific settings (including storing your `openrouter_api_key` through the app UI if implemented).
4. **Tailor Resume:** Trigger the tailored generation. The backend will interface with OpenRouter to refine the resume content.
5. **Export:** Once processed, you can review the results and potentially export them (PDF/Docx features are supported in the backend).

---

## Brave Extension — JD Clipper (Optional)

### What is it?

The `brave-ext/` directory contains a **built-in** Brave/Chrome extension that lets you clip job postings directly from any web page and instantly send them to your local QuickResume server. No manual copy-paste needed — just click and go.

**Note**: This extension is optional. You can use QuickResume without it by manually creating job descriptions in the web UI.

### How it works

1. You open a job posting in Brave.
2. You click the extension icon and press **Pick Element on Page**.
3. You hover over the job description element on the page (it highlights in blue) and click it.
4. The extension sends the element's HTML to OpenRouter, which extracts the job title, company, and description text into structured JSON.
5. That JSON is pushed to your local QuickResume server (`/api/job-descriptions/push/`).
6. A green **✓ JD Added** toast appears on the page confirming success.

### Setup the Extension

**Before starting**: Make sure the QuickResume server is already running on port 8888:
```bash
python manage.py runserver 8888
```

**Steps to load the extension**:

1. Open `brave://extensions` in the address bar of Brave (or `chrome://extensions` for Chrome)
2. Toggle **Developer mode** (switch in the top-right corner)
3. Click **Load unpacked**
4. Navigate to the `brave-ext/` folder in this project and select it
5. The extension icon will appear in your toolbar — click it to pin for easy access

### Configuring the Extension

Click the extension icon to open the settings popup. You **must** configure:

| Setting | Value |
|---------|-------|
| **OpenRouter API Key** | Your key from [openrouter.ai/keys](https://openrouter.ai/keys). **Required.** |
| **Model** | Model for parsing job descriptions. Defaults to free `meta-llama/llama-3.2-3b-instruct:free`. Recommended: `google/gemini-flash-1.5-8b` for better accuracy. |

Settings are saved automatically when you blur each field.

### Using the Extension

Once configured:
1. Navigate to any job posting on any website
2. Click the extension icon in your toolbar
3. Click **Pick Element on Page**
4. Hover over the job description text (it highlights in blue) and click it
5. The extension parses the job posting and sends it to QuickResume
6. You'll see a green **✓ JD Added** confirmation toast
7. Go back to `http://127.0.0.1:8888/` and the job description is ready to use

### Extension Requirements

- **QuickResume server must be running** on port 8888 (not configurable)
- **Valid OpenRouter API key** configured in the extension popup
- **JavaScript enabled** in your browser

### Troubleshooting the Extension

| Issue | Solution |
|-------|----------|
| Extension doesn't appear | Reload the extension on `brave://extensions` or restart Brave |
| "JD Added" doesn't show | Check that the server is running on port 8888 |
| Parsing fails or is inaccurate | Try switching to a better model like `google/gemini-flash-1.5-8b` |
| Changes don't take effect | Reload extension for manifest/JS changes; close/reopen popup for settings |

---

## Workflow Example

1. **Start the server**: `python manage.py runserver 8888`
2. **Open QuickResume**: Navigate to `http://127.0.0.1:8888/`
3. **Add a master resume**: Upload or paste your base resume
4. **Use the extension** *(optional)*: Find a job posting online → click extension → pick the JD element → it gets added automatically
5. **Or manually add a job description**: Paste or upload the job posting in the web UI
6. **Generate tailored resume**: Select your base resume + job description → click Generate
7. **Review and export**: Download the PDF or copy the tailored resume text
