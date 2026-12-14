"""Verify quoted equations, rational elimination and review fallback with synthetic readings."""
import unittest
from copy import deepcopy

from app.services.question_linear_conditions import verify_linear_conditions


def problem(names, variable_unit, domain, equations, target):
    source = [q for q, *_ in equations]
    variables = [
        dict(id=name, meaning=meaning, unit=variable_unit, domain=domain,
             quote=next(q for q in source if meaning in q and variable_unit in q))
        for name, meaning in names.items()
    ]
    rows = [dict(quote=q, coefficients=c, rhs=rhs, unit=u, rates=r) for q, c, rhs, u, r in equations]
    q, c, u = target
    return "。".join([*source, q]) + "？", dict(
        family="linear", variables=variables, equations=rows,
        target=dict(quote=q, coefficients=c, unit=u, rates={}),
    )


def tickets():
    return problem(
        {"a": "成人票", "b": "学生票"}, "张", "nonnegative_integer",
        [("成人票和学生票共10张", {"a": 1, "b": 1}, 10, "张", {}),
         ("成人票每张8元、学生票每张5元，共65元", {"a": 8, "b": 5}, 65, "元",
          {"a": "元/张", "b": "元/张"})],
        ("成人票多少张", {"a": 1}, "张"),
    )


class LinearConditionTests(unittest.TestCase):
    def test_ticket_rates_must_match_their_own_subjects(self):
        stem, data = tickets()
        row = data["equations"][1]
        row.update(quote=row["quote"].replace("65元", "68元"), rhs=68)
        stem = stem.replace("65元", "68元")
        options = ("4张", "6张")
        self.assertEqual(verify_linear_conditions(stem, options, data).indices, (1,))
        data["target"]["coefficients"] = {"b": 1}
        self.assertEqual(verify_linear_conditions(stem, options, data).status, "unsupported")
        data["target"]["coefficients"] = {"a": 1}
        row["coefficients"] = {"a": 5, "b": 8}
        self.assertEqual(verify_linear_conditions(stem, options, data).status, "unsupported")

    def test_tickets_and_current_options(self):
        stem, data = tickets()
        result = verify_linear_conditions(stem, ("7张", "5张", "4张"), data)
        self.assertEqual((result.status, result.answer, result.indices), ("solved", "5", (1,)))
        self.assertIn(data["equations"][1]["quote"], result.explanation)
        for options in (("5张", "5"), ("5元", "4张"), ("3", "4")):
            self.assertEqual(verify_linear_conditions(stem, options, data).status, "unsupported")

    def test_rate_mixture_and_converted_time_option(self):
        stem, data = problem(
            {"a": "步行", "b": "骑车"}, "小时", "positive",
            [("步行和骑车共2小时", {"a": 1, "b": 1}, 2, "小时", {}),
             ("步行每小时4千米，骑车每小时12千米，合计20千米", {"a": 4, "b": 12}, 20,
              "千米", {"a": "千米/小时", "b": "千米/小时"})],
            ("步行用了多少小时", {"a": 1}, "小时"),
        )
        result = verify_linear_conditions(stem, ("30分钟", "1小时"), data)
        self.assertEqual((result.answer, result.indices), ("1/2", (0,)))

    def test_infer_unit_prices_from_two_purchase_totals(self):
        stem, data = problem(
            {"a": "甲票", "b": "乙票"}, "元/张", "positive",
            [("甲票与乙票单价均以元/张计，买2张甲票和1张乙票共11元",
              {"a": 2, "b": 1}, 11, "元", {"a": "张", "b": "张"}),
             ("买1张甲票和2张乙票共13元", {"a": 1, "b": 2}, 13, "元", {"a": "张", "b": "张"})],
            ("甲票单价为多少元/张", {"a": 1}, "元/张"),
        )
        result = verify_linear_conditions(stem, ("3元/张", "5元/张"), data)
        self.assertEqual((result.answer, result.indices), ("3", (0,)))

    def test_unique_target_without_unique_variables(self):
        stem, data = problem(
            {"a": "甲", "b": "乙", "c": "丙"}, "元", "real",
            [("甲与乙共3/2元", {"a": 1, "b": 1}, "3/2", "元", {}),
             ("丙有2元", {"c": 1}, 2, "元", {})],
            ("甲乙丙总计多少元", {"a": 1, "b": 1, "c": 1}, "元"),
        )
        self.assertEqual(verify_linear_conditions(stem, (), data).answer, "7/2")
        data["target"]["coefficients"] = {"a": 1}
        self.assertEqual(verify_linear_conditions(stem, (), data).status, "unsupported")

    def test_model_disagreement_or_unverified_evidence_defers(self):
        stem, original = tickets()
        for case in ("contradictory", "integer", "coefficient", "rate", "partial", "unknown", "nonlinear"):
            with self.subTest(case=case):
                data = deepcopy(original)
                text = stem
                if case == "contradictory":
                    row = dict(data["equations"][0], quote="成人票和学生票共9张", rhs=9)
                    data["equations"].append(row)
                    text = text.replace("。成人票多少", "。" + row["quote"] + "。成人票多少")
                elif case == "integer":
                    text = text.replace("65", "64")
                    row = data["equations"][1]
                    row.update(quote=row["quote"].replace("65", "64"), rhs=64)
                elif case == "coefficient":
                    data["equations"][1]["coefficients"]["a"] = 81
                elif case == "rate":
                    data["equations"][1]["rates"]["a"] = "张/元"
                elif case == "partial":
                    text += "且成人票须成对出售"
                elif case == "unknown":
                    data["target"]["coefficients"] = {"d": 1}
                else:
                    text = text.replace("共10张", "乘积为10张")
                    for item in [*data["variables"], data["equations"][0]]:
                        item["quote"] = item["quote"].replace("共10张", "乘积为10张")
                self.assertEqual(verify_linear_conditions(text, (), data).status, "unsupported")


if __name__ == "__main__":
    unittest.main()
