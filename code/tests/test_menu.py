"""Guest menu mapping from a MenuV3 payload."""

import unittest

from app.menu import to_guest_menu


class GuestMenuMappingTests(unittest.TestCase):
    def test_category_image_url_comes_from_group_button_image_url(self) -> None:
        menu = to_guest_menu(
            {
                "id": "104222",
                "name": "Маркет",
                "itemsGroups": [
                    {
                        "id": "group-ready",
                        "name": "Готовая еда",
                        "buttonImageUrl": "https://cdn.example/ready.webp",
                        "items": [
                            {
                                "name": "Сырники",
                                "productId": "dish-1",
                                "sizePrices": [
                                    {
                                        "price": 62,
                                        "isDefault": True,
                                        "buttonImageUrl": "https://cdn.example/syrniki.webp",
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "id": "group-fruit",
                        "name": "Фрукты и ягоды",
                        "items": [],
                    },
                ],
            }
        )

        self.assertEqual(menu.categories[0].image_url, "https://cdn.example/ready.webp")
        self.assertEqual(
            menu.categories[0].items[0].sizes[0].image_url,
            "https://cdn.example/syrniki.webp",
        )
        self.assertIsNone(menu.categories[1].image_url)

    def test_hidden_category_is_skipped_even_with_image(self) -> None:
        menu = to_guest_menu(
            {
                "id": "104222",
                "name": "Маркет",
                "itemsGroups": [
                    {
                        "id": "group-hidden",
                        "name": "Скрытый",
                        "isHidden": True,
                        "buttonImageUrl": "https://cdn.example/hidden.webp",
                        "items": [],
                    },
                    {
                        "id": "group-open",
                        "name": "Открытый",
                        "buttonImageUrl": "https://cdn.example/open.webp",
                        "items": [],
                    },
                ],
            }
        )

        self.assertEqual([category.id for category in menu.categories], ["group-open"])
        self.assertEqual(menu.categories[0].image_url, "https://cdn.example/open.webp")
