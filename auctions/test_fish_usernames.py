"""The made-up username a new account starts with: adjective-noun-1234."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from auctions import fish_usernames
from auctions.account_adapter import FishAuctionsAccountAdapter
from auctions.fish_usernames import ADJECTIVES, NOUNS, fish_username, unique_fish_username
from auctions.validators import USERNAME_VALIDATORS

FISH_USERNAME_RE = r"^[a-z]+-[a-z]+-\d{4}$"


class FishUsernameTests(TestCase):
    def test_shape(self):
        for _ in range(50):
            self.assertRegex(fish_username(), FISH_USERNAME_RE)

    def test_lists_are_a_few_hundred_clean_unique_words(self):
        words = ADJECTIVES + NOUNS
        self.assertGreaterEqual(len(words), 250)
        self.assertEqual(len(ADJECTIVES), len(set(ADJECTIVES)))
        self.assertEqual(len(NOUNS), len(set(NOUNS)))
        for word in words:
            self.assertRegex(word, r"^[a-z]+$")

    def test_every_possible_name_is_a_valid_username(self):
        longest = f"{max(ADJECTIVES, key=len)}-{max(NOUNS, key=len)}-9999"
        for validator in USERNAME_VALIDATORS:
            validator(longest)
        self.assertLessEqual(len(longest), 150)

    def test_collision_retries(self):
        User.objects.create_user("taken-name-0001")
        with patch.object(fish_usernames, "fish_username", side_effect=["Taken-Name-0001", "free-name-0002"]):
            self.assertEqual(unique_fish_username(), "free-name-0002")

    def test_gives_up_on_retrying_with_a_longer_name(self):
        User.objects.create_user("taken-name-0001")
        with patch.object(fish_usernames, "fish_username", return_value="taken-name-0001"):
            name = unique_fish_username()
        self.assertTrue(name.startswith("taken-name-0001"))
        self.assertNotEqual(name, "taken-name-0001")

    def test_adapter_uses_it_when_there_is_no_name(self):
        user = User(email="someone@example.com")
        FishAuctionsAccountAdapter().populate_username(None, user)
        self.assertRegex(user.username, FISH_USERNAME_RE)
