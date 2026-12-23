# Nammane (ನಮ್ಮ ಮನೆ) — Family Life OS

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)

**Nammane** (meaning "Our Home" in Kannada) is a private, self-hosted family life management system. It acts as a single, secure place for everything that matters—from medical history and ongoing medicines to insurance policies and family documents. 

Designed to be hosted entirely for **free** on the Oracle Cloud Free Tier, it uses Google Drive for file storage and Google Sheets as its database. No third-party apps, no subscriptions, just your data in your control.

## ✨ Features

- **Health Module**: Track medical visits, upload prescriptions, blood reports, and manage ongoing family medicines.
- **Vitals Log**: Record blood pressure, glucose (fasting, before and after food), HbA1c, weight, height or anything else measurable. See it as a graph over time and share it as a PDF.
- **Download & Share**: Save any file, or send it straight to WhatsApp or Mail from the phone's share sheet (sharing needs HTTPS).
- **Insurance Tracker**: Keep all health, life, and vehicle insurance policies in one place. Never miss a premium due date.
- **Documents Vault (WIP)**: Securely store Identity cards (PAN, Aadhaar, Passports), Property documents, and vehicle RCs.
- **Smart Photo Uploads**: Photos are compressed in the browser before upload. Two or more images (including ones added later on edit) are auto-merged into a single multi-page PDF. Existing PDFs are left as separate files.
- **Zero Cost & Private**: Hosted on free-tier infrastructure. Data lives privately in your Google Drive and Google Sheets.
- **PIN-Protected & Secure**: 4-digit PIN authentication (separate read-only and read/write PINs) with built-in rate limiting (12-hour lockout after 5 different wrong PINs) to prevent brute-force attacks.
- **Mobile-Responsive**: Clean, simple Bootstrap 5 frontend accessible from any device.

## 🛠 Tech Stack

- **Frontend**: HTML5, Bootstrap 5, Vanilla JS
- **Backend**: Python 3, Flask
- **Storage/DB**: Google Drive API, Google Sheets API
- **Deployment**: Gunicorn + systemd on Oracle Cloud Free Tier (Ubuntu)

## 📁 How It Works

Nammane doesn't run its own complex database. Instead, it organizes a dedicated `Nammane/` folder in your Google Drive, sorting uploaded files into neat subdirectories automatically. Structured data (like medicine schedules, document metadata, and insurance profiles) are written to a single Google Sheet with multiple tabs. 

## 🚀 Getting Started

### Prerequisites
1. Python 3.8+
2. A Google Cloud Console project with **Google Drive API** and **Google Sheets API** enabled.
3. A Google Service Account JSON credentials file.
4. An empty Google Sheet and a base Google Drive folder.

### Environment Variables
Create a `.env` file in the root directory based on `.env.example`:

```env
READ_PIN=1111
WRITE_PIN=2222
SPREADSHEET_ID=your_google_sheet_id
DRIVE_ROOT_FOLDER_ID=your_google_drive_folder_id
```

### Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/yourusername/nammane.git
   cd nammane
   ```

2. Create and activate a virtual environment:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Initialize the Google Sheets structure:
   ```bash
   python init_gsheets.py
   ```

5. Run the application locally:
   ```bash
   flask run
   ```

### Tests
The tests run against an in-memory fake of Google Sheets and Drive, so they need no credentials:
```bash
python -m unittest tests.test_app
```

## 📖 Developer Documentation

For detailed information on the application architecture, Google Drive/Sheets database schemas, authentication control flows, and client-side processing (mobile camera capture, image cropping, compression, and PDF generation including incremental edit merges), please refer to the [DEVELOPER.md](DEVELOPER.md) file.

## 🚀 Deploy

Pushing to `main` auto-deploys to the Oracle Cloud VM via GitHub Actions (git sync → `pip install` → `systemctl restart nammane`).

One-time setup (SSH key + GitHub secrets + passwordless `systemctl`): see [DEVELOPER.md §7](DEVELOPER.md#7-automated-deploy-github--oracle-cloud).

## 🛣 Roadmap
The system structure is ready for expansion. Future modules include:
- **Finance**: Investments, Loans, Taxes
- **Property**: Khata, Sale deeds, Encumbrance Certificates
- **Vehicles**: Service records, PUC tracking
- Expiry alerts for Identity Documents (Passports, DL)

## 📝 License
This project is open-source and available under the [MIT License](LICENSE).
