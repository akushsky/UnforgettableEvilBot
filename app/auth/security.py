from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify Password.

    Args:
        plain_password: Description of plain_password.
        hashed_password: Description of hashed_password.

    Returns:
        bool: Description of return value.
    """
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    """Get Password Hash.

    Args:
        password: Description of password.

    Returns:
        str: Description of return value.
    """
    return pwd_context.hash(password)
