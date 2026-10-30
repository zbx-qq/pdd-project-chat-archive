"""Separate verified platform service cards from the product's main gallery."""
from urllib.parse import urlsplit


# This exact asset was present at the end of two unrelated product galleries.
# Its downloaded contents were inspected: a platform delivery/compensation card,
# not a product photograph. Match its path across image-transform queries only.
PLATFORM_SERVICE_CARDS = {
    ('promotion.pddpic.com', '/promo/ddp/houtiannei/3fbe446c-5647-4c19-8865-a1f5980e7f4e.png'):
        'platform_delivery_promotion_card',
}


def split_main_images(urls):
    images, excluded = [], []
    for url in urls or []:
        parts = urlsplit(url)
        reason = PLATFORM_SERVICE_CARDS.get((parts.hostname, parts.path))
        if reason and parts.scheme == 'https' and not parts.username and not parts.password and parts.port in (None, 443):
            excluded.append({'url': url, 'reason': reason})
        else:
            images.append(url)
    return images, excluded


def clean_main_gallery(product):
    """Clean an in-memory product, keeping excluded URLs and the removal reason."""
    images, excluded = split_main_images(product.get('main_images'))
    if excluded:
        product['main_images'] = images or None
        notes = product.setdefault('excluded_main_images', [])
        for item in excluded:
            if item not in notes:
                notes.append(item)
    return product
