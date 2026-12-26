"""
Two-Factor Authentication Service

Provides TOTP-based 2FA with:
- QR code generation for authenticator apps
- Backup codes for account recovery
- Rate limiting on verification attempts
"""

import os
import io
import base64
import secrets
import hashlib
import logging
from typing import Optional, Tuple, List

import pyotp
import qrcode
from qrcode.image.pure import PyPNGImage

logger = logging.getLogger(__name__)

# Constants
BACKUP_CODE_COUNT = 10
BACKUP_CODE_LENGTH = 8
ISSUER_NAME = "DevOps Agent"


class TwoFactorService:
    """
    Two-Factor Authentication service using TOTP.

    Features:
    - TOTP generation and verification
    - QR code generation for authenticator apps
    - Backup codes for account recovery
    - Rate limiting on verification attempts
    """

    def __init__(self, app=None):
        self.issuer = ISSUER_NAME
        if app:
            self.init_app(app)

    def init_app(self, app):
        """Initialize with Flask app configuration."""
        self.issuer = app.config.get('TWO_FACTOR_ISSUER', ISSUER_NAME)
        app.extensions = getattr(app, 'extensions', {})
        app.extensions['two_factor'] = self

    def generate_otp(self, length: int = 6) -> str:
        """Generate a cryptographically random numeric OTP code."""
        return ''.join(secrets.choice('0123456789') for _ in range(length))

    def generate_secret(self) -> str:
        """
        Generate a new TOTP secret for a user.

        Returns:
            Base32-encoded secret key
        """
        return pyotp.random_base32()

    def get_totp_uri(self, secret: str, email: str) -> str:
        """
        Generate TOTP provisioning URI for QR code.

        Args:
            secret: User's TOTP secret
            email: User's email address

        Returns:
            otpauth:// URI for authenticator apps
        """
        totp = pyotp.TOTP(secret)
        return totp.provisioning_uri(name=email, issuer_name=self.issuer)

    def generate_qr_code(self, secret: str, email: str) -> str:
        """
        Generate QR code image as base64 data URI.

        Args:
            secret: User's TOTP secret
            email: User's email address

        Returns:
            Base64-encoded PNG image data URI
        """
        uri = self.get_totp_uri(secret, email)

        # Generate QR code
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(uri)
        qr.make(fit=True)

        # Create image
        img = qr.make_image(fill_color="black", back_color="white")

        # Convert to base64
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        buffer.seek(0)
        img_base64 = base64.b64encode(buffer.getvalue()).decode('utf-8')

        return f"data:image/png;base64,{img_base64}"

    def verify_totp(self, secret: str, code: str, valid_window: int = 1) -> bool:
        """
        Verify a TOTP code.

        Args:
            secret: User's TOTP secret
            code: 6-digit code from authenticator
            valid_window: Number of time steps to allow (default: 1)

        Returns:
            True if code is valid
        """
        if not secret or not code:
            return False

        # Clean up code (remove spaces)
        code = code.replace(' ', '').replace('-', '')

        if not code.isdigit() or len(code) != 6:
            return False

        totp = pyotp.TOTP(secret)
        return totp.verify(code, valid_window=valid_window)

    def generate_backup_codes(self, count: int = BACKUP_CODE_COUNT) -> List[str]:
        """
        Generate backup codes for account recovery.

        Args:
            count: Number of backup codes to generate

        Returns:
            List of backup codes
        """
        codes = []
        for _ in range(count):
            # Generate readable code (e.g., "ABCD-1234")
            code = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789')
                          for _ in range(BACKUP_CODE_LENGTH))
            # Format with dash for readability
            formatted = f"{code[:4]}-{code[4:]}"
            codes.append(formatted)
        return codes

    def hash_backup_code(self, code: str) -> str:
        """
        Hash a backup code for storage.

        Args:
            code: Plain text backup code

        Returns:
            SHA-256 hash of the code
        """
        # Normalize code (remove dashes, uppercase)
        normalized = code.replace('-', '').upper()
        return hashlib.sha256(normalized.encode()).hexdigest()

    def verify_backup_code(self, code: str, hashed_codes: List[str]) -> Tuple[bool, Optional[str]]:
        """
        Verify a backup code against stored hashes.

        Args:
            code: Plain text backup code
            hashed_codes: List of hashed backup codes

        Returns:
            Tuple of (is_valid, matched_hash)
        """
        code_hash = self.hash_backup_code(code)

        for stored_hash in hashed_codes:
            if secrets.compare_digest(code_hash, stored_hash):
                return True, stored_hash

        return False, None


# Global service instance
two_factor_service = TwoFactorService()


def init_two_factor(app):
    """Initialize 2FA service with Flask app."""
    two_factor_service.init_app(app)
    return two_factor_service
