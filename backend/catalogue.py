"""What can be donated, and how it is named on screen."""

BUNDLE_SIZE = 5
MAX_DONATION = 200  # keeps one donation inside DynamoDB's 100-item transaction limit

ITEMS = {
    "blanket": {"one": "blanket", "many": "blankets", "sizes": ["single", "double"]},
    "jacket": {"one": "jacket", "many": "jackets", "sizes": ["child", "medium", "large"]},
}


def is_known(item, size):
    return item in ITEMS and size in ITEMS[item]["sizes"]


def kind_name(item, size, quantity=0):
    return f"{size} {ITEMS[item]['one' if quantity == 1 else 'many']}"


def describe(quantity, item, size):
    """describe(5, "blanket", "single") is "5 single blankets"."""
    return f"{quantity} {kind_name(item, size, quantity)}"
