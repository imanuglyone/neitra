from __future__ import annotations

import unittest

from pathlib import Path
import tempfile

from neitra_engine.core import handle
from neitra_engine.pii_rules import candidates



def found(text: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for start, end, category, _reason in candidates(text):
        result.setdefault(category, []).append(text[start:end])
    return result


class ProseRulesTest(unittest.TestCase):
    def test_labelled_identifiers_without_a_colon(self):
        text = "ООО «Ромашка», ИНН 7701234567, КПП 770101001, ОГРН 1027700132195, СНИЛС 112-233-445 95."
        result = found(text)
        self.assertEqual(result["inn"], ["7701234567"])
        self.assertEqual(result["kpp"], ["770101001"])
        self.assertEqual(result["ogrn"], ["1027700132195"])
        self.assertEqual(result["snils"], ["112-233-445 95"])
        self.assertEqual(result["organization"], ["ООО «Ромашка»"])

    def test_identifier_label_requires_the_right_digit_count(self):
        self.assertNotIn("inn", found("ИНН 12345"))
        self.assertNotIn("kpp", found("КПП 1234567890123"))

    def test_passport_department_code_and_birth_date(self):
        text = ("паспорт серия 45 10 № 123456, код подразделения 770-001. "
                "Дата рождения: 15 мая 1985 г. Родился 01.02.1990.")
        result = found(text)
        self.assertEqual(result["passport"], ["45 10 № 123456", "770-001"])
        self.assertEqual(result["birthdate"], ["15 мая 1985 г.", "01.02.1990"])

    def test_other_dates_are_not_birth_dates(self):
        self.assertNotIn("birthdate", found("Договор от 12.03.2026, срок до 31.12.2027."))

    def test_bank_account_card_and_vehicle(self):
        text = ("Р/с 40702810400000012345, к/с 30101810400000000225. "
                "Карта 4111 1111 1111 1111. Госномер А123ВС799, VIN XTA210930Y2765432.")
        result = found(text)
        self.assertEqual(result["account"][:3], ["40702810400000012345", "30101810400000000225", "4111 1111 1111 1111"])
        self.assertEqual(result["vehicle"], ["А123ВС799", "XTA210930Y2765432"])

    def test_card_needs_a_valid_checksum(self):
        self.assertNotIn("account", found("Номер 4111 1111 1111 1112."))

    def test_names_in_oblique_cases_and_prose_addresses(self):
        text = ("Договор с Ивановым Иваном Петровичем и Петровой Анной Сергеевной. "
                "Адрес: 119019, г. Москва, ул. Новый Арбат, д. 10, кв. 25. "
                "Офис: Невский пр-т, дом 5, корп. 2, оф. 7.")
        result = found(text)
        self.assertEqual(result["person"], ["Ивановым Иваном Петровичем", "Петровой Анной Сергеевной"])
        self.assertEqual(len(result["address"]), 2)

    def test_phones_with_a_bracketed_city_code(self):
        result = found("Телефон: (83955) 970-479; факс (495) 123-45-67; код (123) 45.")
        self.assertEqual(result["phone"], ["(83955) 970-479", "(495) 123-45-67"])

    def test_a_patronymic_alone_on_a_line_is_a_person(self):
        self.assertEqual(found("Павлович")["person"], ["Павлович"])
        self.assertEqual(found("Денисович")["person"], ["Денисович"])

    def test_ocr_preparation_keeps_text_on_a_mostly_white_page(self):
        from PIL import Image, ImageDraw
        from neitra_engine.ocr import _prepare_for_ocr
        page = Image.new("RGB", (1650, 2300), "white")
        ImageDraw.Draw(page).text((80, 80), "Text", fill=(70, 70, 70))
        prepared, _scale = _prepare_for_ocr(page)
        self.assertLess(prepared.getextrema()[0], 120)

    def test_first_name_with_a_surname_in_any_case(self):
        text = ("Передать Козлову Петру и Ивану Сидорову. Звонила Мария Иванова, "
                "писали Павлу Орлову, Ильёй Смирновым и Любовь Громова.")
        result = found(text)["person"]
        for expected in ("Козлову Петру", "Ивану Сидорову", "Мария Иванова", "Павлу Орлову", "Любовь Громова"):
            self.assertIn(expected, result)

    def test_a_lone_first_name_or_ordinary_capitalised_words_are_not_names(self):
        self.assertNotIn("person", found("Пётр пришёл. Договор Поставки заключён в Москве. Анна."))

    def test_ip_addresses_and_links(self):
        text = "Сервер 192.168.1.15, шлюз 10.0.0.1. Сайт https://example.ru/profile/123, www.test.org/a?b=1."
        result = found(text)
        self.assertEqual(result["ip"], ["192.168.1.15", "10.0.0.1"])
        self.assertEqual(result["url"], ["https://example.ru/profile/123", "www.test.org/a?b=1"])

    def test_dates_versions_and_amounts_are_not_ip_addresses(self):
        self.assertNotIn("ip", found("Версия 1.2.3, дата 12.03.2026, сумма 125.000,50, 300.400.500.600"))

    def test_amounts_and_plain_numbers_stay_untouched(self):
        self.assertEqual(found("Сумма 125 000,50 руб., позиция 15, итого 2026 шт."), {})


class TxtUsesRichDetectorTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.directory = Path(root.name)
        self.source = self.directory / "doc.txt"
        (self.directory / "out").mkdir()

    def analyze(self, text):
        self.source.write_text(text, encoding="utf-8")
        response = handle({"v": 1, "op": "analyze", "path": str(self.source)})
        self.assertTrue(response["ok"], response)
        return response

    def test_txt_analysis_covers_more_than_email_and_phone(self):
        analysis = self.analyze("Иванов Иван Петрович, ИНН 772012345678, тел. 8 916 123-45-67")
        categories = {item["category"] for item in analysis["findings"]}
        self.assertTrue({"person", "inn", "phone"} <= categories, categories)

    def test_txt_export_hides_all_chosen_values_with_no_residual(self):
        analysis = self.analyze("Паспорт 45 10 123456; дата рождения 15.05.1985; mail a@b.example")
        response = handle({
            "v": 1, "op": "export", "path": str(self.source),
            "source_sha256": analysis["document"]["sha256"],
            "output_dir": str(self.directory / "out"),
            "decisions": [{"id": item["id"], "action": "redact"} for item in analysis["findings"]],
        })
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["output"]["residual_findings"], 0)


if __name__ == "__main__":
    unittest.main()
