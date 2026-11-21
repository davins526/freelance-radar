"""Strip personal contact identifiers before publication text leaves the machine."""
import re

PLACEHOLDER = '[контакт скрыт]'
EMAIL = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+')
PHONE = re.compile(r'(?<![\d+])(?:\+7|8)(?:[\s\-().]*\d){10}(?!\d)')
MESSENGER = re.compile(r'(?i)\b(?:https?://)?(?:t\.me|telegram\.me|wa\.me|whatsapp\.com|vk\.me|viber\.click|skype:)[^\s<>"\']+')
HANDLE = re.compile(r'(?<![\w@/])@[A-Za-z][A-Za-z0-9_]{3,31}\b')


def redact(value):
    """Replace phone, e-mail and messenger identifiers; technical content is kept."""
    if not isinstance(value, str) or not value:
        return ''
    text = EMAIL.sub(PLACEHOLDER, value)
    text = PHONE.sub(PLACEHOLDER, text)
    text = MESSENGER.sub(PLACEHOLDER, text)
    return HANDLE.sub(PLACEHOLDER, text)


def redact_state(state):
    """Apply redaction to the text fields of a model request payload."""
    return {key: redact(value) if isinstance(value, str) else value for key, value in state.items()}