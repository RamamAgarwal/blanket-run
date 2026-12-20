"""What can be donated, and how it is named on screen."""

BUNDLE_SIZE = 5
MAX_DONATION = 200  # keeps one donation inside DynamoDB's 100-item transaction limit

ITEMS = {
    "blanket": {"one": "blanket", "many": "blankets", "sizes": ["single", "double"]},
    "jacket": {"one": "jacket", "many": "jackets", "sizes": ["child", "medium", "large"]},
}


# Where a new shelter or collection point can say it is: real parts of Lucknow, with
# rough positions. A place that signs up is put at the middle of the part it names,
# which is near enough to say which shelter is closer.
AREAS = {
    "Alambagh": ("26.8140", "80.9020"),
    "Aliganj": ("26.8935", "80.9420"),
    "Aminabad": ("26.8460", "80.9280"),
    "Charbagh": ("26.8320", "80.9190"),
    "Chowk": ("26.8680", "80.9040"),
    "Daliganj": ("26.8720", "80.9330"),
    "Gomti Nagar": ("26.8500", "80.9990"),
    "Hazratganj": ("26.8505", "80.9460"),
    "Indira Nagar": ("26.8870", "80.9950"),
}


def is_known(item, size):
    return item in ITEMS and size in ITEMS[item]["sizes"]


def kind_name(item, size, quantity=0):
    return f"{size} {ITEMS[item]['one' if quantity == 1 else 'many']}"


def describe(quantity, item, size):
    """describe(5, "blanket", "single") is "5 single blankets"."""
    return f"{quantity} {kind_name(item, size, quantity)}"
