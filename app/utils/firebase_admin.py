import firebase_admin
from firebase_admin import credentials, auth, db
from dotenv import load_dotenv
import os
import json
from pathlib import Path

load_dotenv()

_API_ROOT = Path(__file__).resolve().parents[2]


def _is_production() -> bool:
    return os.getenv("ENVIRONMENT", "").lower() in ("production", "prod") or os.getenv(
        "RAILWAY_ENVIRONMENT", ""
    ).lower() == "production"


def _should_use_local_service_account_file() -> bool:
    allow_local_env = os.getenv("ALLOW_LOCAL_FIREBASE_SERVICE_ACCOUNT_FILE")
    if allow_local_env is not None and allow_local_env.lower() == "true":
        return True
    if allow_local_env is not None and allow_local_env.lower() == "false":
        return False
    # Local dev default: use gitignored adminsdk JSON when present (prod never does).
    return not _is_production()


def _find_default_service_account_file():
    """Use downloaded Firebase service account JSON in the API project root."""
    matches = sorted(_API_ROOT.glob("*firebase-adminsdk*.json"))
    if matches:
        return str(matches[0])
    return None


def initialize_firebase():
    """
    Initialize Firebase Admin SDK with proper service account credentials
    """
    if firebase_admin._apps:
        return
    
    try:
        # Try multiple credential sources in order of preference
        
        # Option 1: Service account file path from env
        service_account_path = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH")
        if service_account_path and os.path.exists(service_account_path):
            cred = credentials.Certificate(service_account_path)
            firebase_admin.initialize_app(cred, {
                'databaseURL': os.getenv("FIREBASE_RTDB_URL")
            })
            print("Firebase initialized with service account file")
            return

        # Option 2: Service account JSON file in project root (local dev only; file must be gitignored)
        if _should_use_local_service_account_file():
            default_service_account = _find_default_service_account_file()
            if default_service_account:
                cred = credentials.Certificate(default_service_account)
                firebase_admin.initialize_app(cred, {
                    'databaseURL': os.getenv("FIREBASE_RTDB_URL")
                })
                print("Firebase initialized with local service account file (dev only):")
                print("  {}".format(default_service_account))
                return
        
        # Option 2: Environment variables (fix the private key formatting)
        if all([
            os.getenv("FIREBASE_PROJECT_ID"),
            os.getenv("FIREBASE_PRIVATE_KEY"),
            os.getenv("FIREBASE_CLIENT_EMAIL")
        ]):
            # Properly format the private key
            private_key = os.getenv("FIREBASE_PRIVATE_KEY")
            
            # Handle different newline formats and ensure proper structure
            if "\\n" in private_key:
                private_key = private_key.replace("\\n", "\n")
            
            # Ensure the key has proper header and footer
            if not private_key.startswith("-----BEGIN"):
                raise ValueError("Private key must start with -----BEGIN")
            
            cred_dict = {
                "type": "service_account",
                "project_id": os.getenv("FIREBASE_PROJECT_ID"),
                "private_key_id": os.getenv("FIREBASE_PRIVATE_KEY_ID"),
                "private_key": private_key,
                "client_email": os.getenv("FIREBASE_CLIENT_EMAIL"),
                "client_id": os.getenv("FIREBASE_CLIENT_ID"),
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                "client_x509_cert_url": f"https://www.googleapis.com/robot/v1/metadata/x509/{os.getenv('FIREBASE_CLIENT_EMAIL')}"
            }
            
            # Validate the credentials before using them
            validate_service_account_creds(cred_dict)
            
            cred = credentials.Certificate(cred_dict)
            firebase_admin.initialize_app(cred, {
                'databaseURL': os.getenv("FIREBASE_RTDB_URL")
            })
            print("Firebase initialized with environment variables")
            return
        
        # Option 3: Try to create service account from JSON string
        firebase_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON")
        if firebase_json:
            try:
                cred_dict = json.loads(firebase_json)
                cred = credentials.Certificate(cred_dict)
                firebase_admin.initialize_app(cred, {
                    'databaseURL': os.getenv("FIREBASE_RTDB_URL")
                })
                print("Firebase initialized with JSON credentials")
                return
            except json.JSONDecodeError as e:
                print("Invalid JSON in FIREBASE_SERVICE_ACCOUNT_JSON: {}".format(e))
        
        # If we get here, we need proper credentials
        print(
            "Firebase credentials not configured; auth and realtime DB features are disabled. "
            "Set FIREBASE_SERVICE_ACCOUNT_PATH or related env vars to enable them."
        )
        return
        
    except Exception as e:
        print("Error initializing Firebase: {}".format(e))
        print("Troubleshooting tips:")
        print("   - Download a fresh service account JSON from Firebase Console")
        print("   - Set FIREBASE_SERVICE_ACCOUNT_PATH or place the JSON in the API root")
        print("   - Verify your service account has Auth admin permissions")
        raise


def _ensure_firebase_initialized():
    if not firebase_admin._apps:
        raise ValueError(
            "Firebase is not configured. Set FIREBASE_SERVICE_ACCOUNT_PATH or related env vars."
        )


def validate_service_account_creds(cred_dict):
    """
    Validate service account credentials before using them
    """
    required_fields = ["type", "project_id", "private_key", "client_email"]
    missing_fields = [field for field in required_fields if not cred_dict.get(field)]
    
    if missing_fields:
        raise ValueError(f"Missing required credential fields: {missing_fields}")
    
    if cred_dict["type"] != "service_account":
        raise ValueError("Credential type must be 'service_account'")
    
    private_key = cred_dict["private_key"]
    if not private_key.startswith("-----BEGIN PRIVATE KEY-----"):
        raise ValueError("Private key format is invalid")


# Initialize Firebase when module is imported
initialize_firebase()


def verify_firebase_token(id_token: str, check_revoked: bool = False):
    """
    Verify Firebase ID token from Authorization header
    """
    try:
        _ensure_firebase_initialized()
        # clock_skew_seconds: client clocks are often 1–2s ahead of the API.
        # Fresh tokens right after login have iat=now on the client; without
        # skew tolerance Firebase rejects them as "Token used too early" (401).
        decoded_token = auth.verify_id_token(
            id_token, check_revoked=check_revoked, clock_skew_seconds=60
        )
        return decoded_token
    except Exception as e:
        print(f"❌ Error verifying Firebase token: {e}")
        raise ValueError("Invalid Firebase token")


def get_user_from_token(id_token: str):
    """
    Get user information from Firebase token
    """
    try:
        decoded_token = verify_firebase_token(id_token)
        return {
            "uid": decoded_token["uid"],
            "email": decoded_token.get("email"),
            "name": decoded_token.get("name"),
            "email_verified": decoded_token.get("email_verified", False)
        }
    except Exception as e:
        print(f"❌ Error getting user from token: {e}")
        raise


def get_database_reference(path: str):
    """
    Get Firebase Realtime Database reference
    """
    try:
        _ensure_firebase_initialized()
        return db.reference(path)
    except Exception as e:
        print(f"❌ Error getting database reference: {e}")
        print("💡 Make sure Firebase is properly initialized with service account credentials")
        raise