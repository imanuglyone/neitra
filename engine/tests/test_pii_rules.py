from __future__ import annotations

import unittest

from neitra_engine.core import EngineError, _candidates as core_candidates
from neitra_engine.pii_rules import MAX_HINT_CHARS, MAX_TEXT_CHARS, _visible_spans, candidates


def make_ogrn(prefix: str) -> str:
    return prefix + str((int(prefix) % 11) % 10)


class PiiRulesTest(unittest.TestCase):
    def test_existing_email_and_formatted_phone_candidates_are_preserved(self):
        text = "Связь: user@example.test, +7 (916) 123-45-67."
        self.assertEqual(candidates(text), core_candidates(text))
        self.assertEqual([item[2] for item in candidates(text)], ["email", "phone"])

    def test_phone_hint_allows_a_contiguous_russian_number(self):
        text = "Телефон 89161234567"
        result = candidates(text, "Контакт.НомТел")
        self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                         [("phone", "89161234567")])

    def test_registry_id_checksums_gate_unhinted_matches(self):
        # Synthetic valid values: the final digits are generated from each
        # public checksum formula, not from any private source document.
        valid_inn10 = "1234567894"
        valid_inn12 = "123456789047"
        valid_snils = "112-233-445 95"
        valid_ogrn = make_ogrn("102770013219")
        text = f"{valid_inn10}; {valid_inn12}; {valid_snils}; {valid_ogrn}"
        result = candidates(text)
        self.assertEqual([item[2] for item in result], ["inn", "inn", "snils", "ogrn"])
        self.assertEqual([text[start:end] for start, end, _, _ in result],
                         [valid_inn10, valid_inn12, valid_snils, valid_ogrn])
        self.assertTrue(all("checksum_valid" in item[3] for item in result))

        invalid_text = "1234567890; 123456789012; 112-233-445 94; 102770013210; " \
                       "0000000000; 00000000000; 0000000000000"
        self.assertEqual(candidates(invalid_text), [])

    def test_hint_keeps_invalid_checksum_as_a_possible_candidate(self):
        text = "1234567890"
        result = candidates(text, "Реквизиты.ИНН")
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0][2], text[result[0][0]:result[0][1]]), ("inn", text))
        self.assertEqual(result[0][3], "ru.inn.hint_checksum_invalid.v1")

    def test_russian_registry_hint_aliases(self):
        cases = [
            ("Смирнова Анна Сергеевна", "ФИО", "person"),
            ("45 09 123456", "Документ.СерНомДок", "passport"),
            ("29.02.2000", "ДатаРожд", "birthdate"),
            ("г. Казань, ул. Пушкина, д. 7, кв. 12", "Адрес.АдрРФ", "address"),
            ("40702810000000000001", "Реквизиты.РС", "account"),
            ("АО «Вектор»", "Организация.НаимПолн", "organization"),
            ("770701001", "КПП", "kpp"),
        ]
        for text, hint, category in cases:
            with self.subTest(hint=hint, text=text):
                result = candidates(text, hint)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0][2], category)
                self.assertEqual(text[result[0][0]:result[0][1]], text)

    def test_address_match_does_not_consume_neighboring_text(self):
        text = "Передано: г. Казань, ул. Пушкина, д. 7, кв. 12; комментарий"
        result = candidates(text, "Адрес")
        self.assertEqual(len(result), 1)
        self.assertEqual(text[result[0][0]:result[0][1]],
                         "г. Казань, ул. Пушкина, д. 7, кв. 12")

    def test_address_field_hint_can_mark_a_plain_location_value(self):
        for text in ("Москва", "Москва, Примерная 1"):
            with self.subTest(text=text):
                result = candidates(text, "Адрес")
                self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                                 [("address", text)])

    def test_full_name_heuristic_requires_a_patronymic_shape(self):
        text = "Сидоров Пётр Алексеевич"
        result = candidates(text)
        self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                         [("person", text)])
        # A first name beside a surname-shaped word is a person even without a patronymic.
        self.assertEqual([item[2] for item in candidates("Сидоров Пётр пришёл")], ["person"])
        self.assertEqual(candidates("Пётр пришёл"), [])
        self.assertEqual(candidates("Сидоров П."), [])
        self.assertEqual(candidates("Раздел А."), [])
        self.assertEqual(candidates("Сидоров П. А.")[0][2], "person")
        self.assertEqual(candidates("Сидоров П. А.", "Фамилия")[0][2], "person")

    def test_full_name_is_found_inside_a_longer_capitalised_run(self):
        text = "ИП Васильев Смирнова Анна Викторовна 781098765432"
        found = [text[a:b] for a, b, category, _ in candidates(text) if category == "person"]
        self.assertEqual(found, ["Смирнова Анна Викторовна"])
        text = "Генеральный Директор Иванов Иван Иванович подписал"
        found = [text[a:b] for a, b, category, _ in candidates(text) if category == "person"]
        self.assertEqual(found, ["Иванов Иван Иванович"])
        text = "Анна Викторовна Смирнова"
        self.assertEqual([text[a:b] for a, b, c, _ in candidates(text)], [text])

    def test_known_inline_labels_select_field_rules_in_plain_text(self):
        def found(text):
            return [(text[a:b], category) for a, b, category, _ in candidates(text)]

        self.assertEqual(found("Паспорт: 4510 123456"), [("4510 123456", "passport")])
        self.assertEqual(found("ИНН: 781098765407 КПП: 781001001"),
                         [("781098765407", "inn"), ("781001001", "kpp")])
        self.assertEqual(found("Адрес: г. Санкт-Петербург, ул. Садовая, д. 12, кв. 34"),
                         [("г. Санкт-Петербург, ул. Садовая, д. 12, кв. 34", "address")])
        self.assertEqual(found("Фамилия: Смирнова"), [("Смирнова", "person")])
        self.assertEqual(found("Дата рождения: 14.03.1985"), [("14.03.1985", "birthdate")])
        self.assertEqual(found("Итого: 508 800,00"), [])
        self.assertEqual(found("Контакт: Петров"), [])

    def test_ledger_amounts_are_not_phone_numbers(self):
        for text in ("508 800,00 508 800,00", "Сальдо 508 800.00 508 800", "8 000 000,00 5 000"):
            self.assertEqual([item for item in candidates(text) if item[2] == "phone"], [], text)
        self.assertEqual([item[2] for item in candidates("8 (900) 123-45-67")], ["phone"])

    def test_ocr_confused_email_is_proposed_without_changing_strict_matches(self):
        text = "Почта а.зтипоуа@уапдех.ги, звоните"
        found = [(text[a:b], category) for a, b, category, _ in candidates(text)]
        self.assertEqual(found, [("а.зтипоуа@уапдех.ги", "email")])
        strict = candidates("ivanov@mail.ru")
        self.assertEqual([(item[2], item[3]) for item in strict], [("email", "email.syntax.v1")])
        self.assertEqual(candidates("цена @ 5 руб."), [])
        self.assertEqual(candidates("a@b"), [])
        self.assertEqual(candidates("Повторить@example.test"), [])

    def test_uppercase_names_require_an_exact_name_field_hint(self):
        text = "ИВАНОВ ИВАН ИВАНОВИЧ"
        result = candidates(text, "ЛичныеДанные.ФИО")
        self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                         [("person", text)])
        self.assertEqual(candidates("ПЕТРОВ", "Фамилия")[0][2], "person")
        self.assertEqual(candidates("Иванов", "Фамилия")[0][2], "person")
        self.assertEqual(candidates("ПЕТРОВ", "Наименование"), [])

    def test_custom_xml_person_and_business_fields_use_semantic_hints(self):
        cases = [
            ("Zoë O'Connor", "ns:PersonSurname", "person"),
            ("李 明", "Subject.PersonName", "person"),
            ("Élodie Martin", "PersonMiddleName", "person"),
            ("Project GmbH", "OrganizationName", "organization"),
            ("Northwind Équipements", "Manufacturer", "organization"),
            ("Deputy Director", "PersonPost", "person"),
            ("Regional Office", "OfficeName", "organization"),
            ("Dock 4, Building B", "DeliveryPlace", "address"),
        ]
        for text, hint, category in cases:
            with self.subTest(hint=hint, text=text):
                result = candidates(text, hint)
                self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                                 [(category, text)])

        # The explicit leaf field resolves an otherwise broad parent hint.
        office = "Border Customs Service"
        self.assertEqual([(item[2], office[item[0]:item[1]]) for item in candidates(
            office, "BorderCustomsOffice OfficeName")], [("organization", office)])
        self.assertEqual(candidates(office, "BorderCustomsOffice"), [])
        self.assertEqual(candidates(office, "BorderCustomsOffice OfficeName DecisionCode"), [])

    def test_address_components_require_address_context_where_appropriate(self):
        cases = [
            ("123456", "SubjectAddressDetails.PostalCode"),
            ("Красноярский край", "Address Region"),
            ("Québec", "Address City"),
            ("Main Street 12B", "Address StreetHouse"),
            ("42", "Address HouseNumber"),
            ("Россия", "Address CounryName"),
            ("RU", "SubjectAddressDetails CountryCode"),
        ]
        for text, hint in cases:
            with self.subTest(hint=hint, text=text):
                result = candidates(text, hint)
                self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                                 [("address", text)])
        self.assertEqual(candidates("RU", "CountryCode"), [])
        self.assertEqual(candidates("Красноярск", "City"), [])
        self.assertEqual(candidates("1234567", "Address PostalCode"), [])

    def test_document_vehicle_and_identity_fields_are_strictly_labelled(self):
        cases = [
            ("PX-2048-A", "PrDocumentNumber", "document"),
            ("DOC-7788", "DocumentID", "document"),
            ("7d1f0030-7c1a-4c3a-a826-1d9dc05cb812", "ns:ElectronicDocumentID", "document"),
            ("ARCH-09-ABC", "ElectronicArchID", "document"),
            ("REC-2026-09", "RecordID", "document"),
            ("GTD-55/26", "GTDDocumentID", "document"),
            ("10000000", "GTDNumber", "document"),
            ("2026-10-03", "SigningDate", "document"),
            ("2026-10-03T12:34:56", "SigningDate", "document"),
            ("2026-10-03", "DocStartDate", "document"),
            ("2026-10-03", "DocValidityDate", "document"),
            ("2026-10-03", "IdentityCardDate", "document"),
            ("2026-10-03", "DateInf", "document"),
            ("2026-10-03T12:34:56Z", "EDocDateTime", "document"),
            ("14:35:02", "TimeInf", "document"),
            ("123456", "LNP", "document"),
            ("12 34", "IdentityCardSeries", "passport"),
            ("123456", "IdentityCardNumber", "passport"),
            ("А123ВС77", "ActiveTransportIdentifier", "vehicle"),
        ]
        for text, hint, category in cases:
            with self.subTest(hint=hint, text=text):
                result = candidates(text, hint)
                self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                                 [(category, text)])

        # ISO date/time hints accept a valid complete value only. A datetime
        # must not degrade into a date-only partial match.
        self.assertEqual(candidates("2026-02-30", "SigningDate"), [])
        self.assertEqual(candidates("2026-10-03T12:34:56Z trailing", "EDocDateTime"), [])
        self.assertEqual(candidates("2026-10-03T25:34:56", "SigningDate"), [])
        self.assertEqual(candidates("2026-10-03", "RateUseDate"), [])
        self.assertEqual(candidates("12", "IdentityCardCode"), [])
        self.assertEqual(candidates("Russian passport", "IdentityCardName"), [])

    def test_customs_declaration_reference_is_validated_and_precisely_spanned(self):
        text = "remark ND=10000000/010126/0000001; technical weight 1.0/2.0/3.0"
        result = candidates(text)
        self.assertEqual([(item[2], text[item[0]:item[1]]) for item in result],
                         [("document", "10000000/010126/0000001")])
        self.assertEqual(candidates("10000000/321399/0000001"), [])
        self.assertEqual(candidates("10000000/010126/000000"), [])

    def test_custom_code_and_trade_fields_remain_out_of_scope(self):
        for hint, text in [
            ("DocumentModeID", "12345"),
            ("PresentedDocumentModeCode", "123456"),
            ("CustomsOffice", "1234567890"),
            ("GoodsGroupInformation ManufacturerOKATO", "123456789"),
            ("GoodsGroupInformation ManufacturerOKTMO", "123456789"),
            ("ManufacturerCode", "123456789"),
            ("DecisionCode", "AB-12345"),
            ("GrossWeight", "123456"),
            ("RateUseDate", "2026-10-03"),
            ("CountryCode", "RU"),
            ("TradeOrigin CountryName", "Exampleland"),
        ]:
            with self.subTest(hint=hint):
                self.assertEqual(candidates(text, hint), [])
        self.assertEqual(candidates("12345678901234567890"), [])

    def test_hinted_placeholders_and_reanalyzed_markers_are_not_candidates(self):
        cases = [
            ("person", "PersonName"),
            ("address", "DeliveryPlace"),
            ("organization", "OrganizationName"),
            ("document", "DocumentID"),
            ("vehicle", "TransportIdentifier"),
        ]
        for _category, hint in cases:
            for marker in (
                "[СКРЫТО]", "[ПОЧТА 1]", "[ТЕЛЕФОН 2]", "[ИНН 3]", "[СНИЛС 1]",
                "[ФИО 1]", "[АДРЕС 1]", "[ПАСПОРТ 1]", "[ДАТА РОЖДЕНИЯ 1]",
                "[СЧЁТ 1]", "[ОРГАНИЗАЦИЯ 1]", "[ОГРН 1]", "[КПП 1]",
                "[ДОКУМЕНТ 1]", "[ТРАНСПОРТ 1]", " б/н ", "без номера",
                "нет", "не указан", "не указано", "-", "--", "n/a",
            ):
                with self.subTest(hint=hint, marker=marker):
                    self.assertEqual(candidates(marker, hint), [])

        mixed = "PX-2048-A [СКРЫТО]"
        result = candidates(mixed, "DocumentID")
        self.assertEqual([(item[2], mixed[item[0]:item[1]]) for item in result],
                         [("document", "PX-2048-A")])
        mail = "user@example.test [СКРЫТО]"
        result = candidates(mail)
        self.assertEqual([mail[item[0]:item[1]] for item in result], ["user@example.test"])

        arbitrary = "left [CUSTOM 1] right"
        self.assertEqual([arbitrary[start:end] for start, end in _visible_spans(arbitrary)],
                         [arbitrary])

    def test_hint_is_used_for_detection_but_never_returned(self):
        result = candidates("Иванов Иван Иванович", "HR.ЛичныеДанные.Фамилия")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][2], "person")
        self.assertNotIn("HR", result[0][3])
        self.assertNotIn("Фамилия", result[0][3])

    def test_unhinted_numbers_dates_and_non_names_are_not_broadly_matched(self):
        text = "ID 1234567890; code 123456789012; tel 89161234567; 31.12.2000; Москва, Ленина"
        self.assertEqual(candidates(text), [])

    def test_boundaries_use_unicode_codepoint_offsets_and_email_wins_overlap(self):
        text = "🙂 пользователь user@example.test и 1234567894; x1234567894"
        result = candidates(text)
        self.assertEqual([item[2] for item in result], ["email", "inn"])
        for start, end, _, _ in result:
            self.assertGreater(end, start)
            self.assertEqual(text[start:end], "user@example.test" if text[start] == "u" else "1234567894")
        self.assertEqual(result[0][0], text.index("user@example.test"))
        self.assertEqual(result[1][0], text.index("1234567894"))

    def test_text_and_result_limits_are_enforced(self):
        with self.assertRaises(EngineError) as too_long:
            candidates("x" * (MAX_TEXT_CHARS + 1))
        self.assertEqual(too_long.exception.code, "RESOURCE_LIMIT")
        with self.assertRaises(EngineError) as long_hint:
            candidates("value", "x" * (MAX_HINT_CHARS + 1))
        self.assertEqual(long_hint.exception.code, "RESOURCE_LIMIT")

        repeated = ";".join(["1234567894"] * 10_001)
        with self.assertRaises(EngineError) as too_many:
            candidates(repeated)
        self.assertEqual(too_many.exception.code, "TOO_MANY_FINDINGS")


if __name__ == "__main__":
    unittest.main()
