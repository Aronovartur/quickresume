# QuickResume

QuickResume is an AI-powered Django web application that helps candidates tailor their resumes to specific job descriptions. By leveraging the OpenRouter API, the application processes a source resume alongside a target job description and generates an optimized, tailored resume.

## Prerequisites

- **Python 3.9+**
- **OpenRouter API Key**: An active API key from [OpenRouter](https://openrouter.ai/) is required for the AI tailoring features.

## Setup Instructions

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

## Brave Extension — JD Clipper

The `brave-ext/` directory contains a Brave/Chrome extension that lets you clip a job posting directly from any web page and push it to your local QuickResume instance with one click.

### How it works

1. You open a job posting in Brave.
2. You click the extension icon and press **Pick Element on Page**.
3. You hover over the job description element on the page (it highlights in blue) and click it.
4. The extension sends the element's HTML to OpenRouter, which extracts the job title, company, and description text into structured JSON.
5. That JSON is pushed to your local QuickResume server (`/api/job-descriptions/push/`).
6. A green **✓ JD Added** toast appears on the page confirming success.

### Loading the extension in Brave

1. Open `brave://extensions` in Brave.
2. Enable **Developer mode** (toggle in the top-right corner).
3. Click **Load unpacked**.
4. Select the `brave-ext/` folder from this project.

The extension icon will appear in your toolbar. Pin it for easy access.

### Configuration

Click the extension icon to open the settings popup:

| Setting | Description |
|---------|-------------|
| **OpenRouter API Key** | Your key from [openrouter.ai/keys](https://openrouter.ai/keys). Required. |
| **Model** | The OpenRouter model used to parse the HTML. Defaults to `meta-llama/llama-3.2-3b-instruct:free`. Recommended: `google/gemini-flash-1.5-8b` for more reliable JSON extraction. |

Settings are saved automatically when you click out of each field.

### Requirements

- The Django server must be running on port **8888** (`python manage.py runserver 8888`).
- A valid OpenRouter API key must be set in the extension popup.

### Reloading after changes

| File changed | Action required |
|---|---|
| `manifest.json` | Reload extension on `brave://extensions` |
| `background.js` | Reload extension on `brave://extensions` |
| `content.js` | Reload extension + refresh the target page |
| `popup.html` / `popup.js` | Close and reopen the popup — no reload needed |
