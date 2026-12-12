class UserError(Exception):
    """Ожидаемая ошибка ввода, которую безопасно показать участнику Discord."""


class UncertainResult(UserError):
    """Discord мог принять публикацию, повторять действие без проверки нельзя."""
