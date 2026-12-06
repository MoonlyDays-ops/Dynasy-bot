"""Offline regression for discord.py 2.7.1's null `label` serialization.

Uses a minimal faithful serializer stub; DOES NOT contact Discord and is NOT an
integration test against a real installed discord.py package.
"""
import ast
import types
import unittest
from pathlib import Path

PATH = Path(__file__).with_name('warn_features.py')
SOURCE = PATH.read_text(encoding='utf-8')
TREE = ast.parse(SOURCE)


class LegacyTextInput:
    def __init__(self, *, label=None, **kwargs):
        self.label = label
        self.kwargs = kwargs
        self.value = None

    def to_component_dict(self):
        # discord.py 2.7.1 discord/components.py line 623 ALWAYS includes label,
        # even if it is None, triggering Discord API 50035 when nested in Label.
        return {'type': 4, 'style': 1, 'label': self.label,
                'custom_id': 'example', 'required': True}


class FakeFileUpload:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def to_component_dict(self):
        return {'type': 19, 'custom_id': 'proof'}


class FakeLabel:
    def __init__(self, *, text, component):
        self.text = text
        self.component = component

    def to_component_dict(self):
        return {'type': 18, 'label': self.text,
                'component': self.component.to_component_dict()}


class FakeModal:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def __init__(self, **kwargs):
        self.children = []

    def add_item(self, item):
        self.children.append(item)

    def to_dict(self):
        return {'components': [item.to_component_dict() for item in self.children]}


fake_discord = types.SimpleNamespace(
    ui=types.SimpleNamespace(TextInput=LegacyTextInput,
                             Label=FakeLabel, FileUpload=FakeFileUpload, Modal=FakeModal),
    TextStyle=types.SimpleNamespace(paragraph=2),
)
classes = {node.name: node for node in TREE.body
           if isinstance(node, ast.ClassDef) and node.name in
           {'ModalTextInput', 'WarnModal', 'IssuerSearchModal', 'RejectReasonModal'}}
code = 'from __future__ import annotations\n' + '\n'.join(
    ast.unparse(classes[name]) for name in
    ('ModalTextInput', 'WarnModal', 'IssuerSearchModal', 'RejectReasonModal')
)
namespace = {'discord': fake_discord}
exec(compile(code, str(PATH), 'exec'), namespace)


class PayloadTests(unittest.TestCase):
    def test_base_serializer_contains_problematic_label(self):
        self.assertIn('label', LegacyTextInput().to_component_dict())

    def assert_clean(self, form):
        payload = form.to_dict()['components']
        self.assertTrue(payload)
        for entry in payload:
            self.assertEqual(entry['type'], 18)
            if entry['component']['type'] == 4:
                self.assertNotIn('label', entry['component'])
        return payload

    def test_warn_modal_has_clean_text_and_file_upload(self):
        payload = self.assert_clean(namespace['WarnModal'](None, 42))
        self.assertEqual([x['component']['type'] for x in payload], [4, 4, 19])

    def test_search_modal_has_clean_text(self):
        payload = self.assert_clean(namespace['IssuerSearchModal'](None))
        self.assertEqual(len(payload), 1)

    def test_reject_modal_has_clean_text(self):
        payload = self.assert_clean(namespace['RejectReasonModal'](None, 42))
        self.assertEqual(len(payload), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
