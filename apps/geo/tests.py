from django.test import SimpleTestCase

from geo.pkw.district_units import (
    gmina_fallback_links,
    okreg_slice_slug,
    plan_rada_gminy_links,
)


class RadaGminyLinkPlanTests(SimpleTestCase):
    def test_one_station_several_okregi_does_not_attach_the_precinct(self):
        """Kondratowice, obwód 1: okręgi 1–4, każdy osobno, nie cała gmina."""
        direct, slices = plan_rada_gminy_links(
            {("021702", "1"): {"1", "2", "3", "4"}},
            {"021702-1": 10},
            {
                ("021702", "1"): 101,
                ("021702", "2"): 102,
                ("021702", "3"): 103,
                ("021702", "4"): 104,
            },
            {
                ("021702", "1"): "wieś Podgaj, osada Jezierzyce Małe",
                ("021702", "4"): "wieś Karczyn",
            },
        )
        self.assertEqual(direct, {})
        by_district = {sl.district_id: sl for sl in slices}
        self.assertEqual(set(by_district), {101, 102, 103, 104})
        self.assertEqual(by_district[104].slug, okreg_slice_slug("021702-1", "4"))
        self.assertIn("Karczyn", by_district[104].name)
        self.assertTrue(all(sl.parent_precinct_id == 10 for sl in slices))

    def test_single_okreg_station_keeps_the_precinct(self):
        direct, slices = plan_rada_gminy_links(
            {("021702", "6"): {"10"}},
            {"021702-6": 16},
            {("021702", "10"): 110},
        )
        self.assertEqual(slices, [])
        self.assertEqual(direct, {110: {16}})

    def test_multi_okreg_gmina_does_not_fall_back_onto_the_municipality(self):
        linked = {104}
        fallback = gmina_fallback_links(
            {("021702", str(n)): 100 + n for n in range(1, 16)},
            linked,
            {"021702": 7},
        )
        self.assertEqual(fallback, {})

    def test_single_okreg_gmina_falls_back_onto_the_municipality(self):
        fallback = gmina_fallback_links(
            {("020101", "1"): 50},
            set(),
            {"020101": 3},
        )
        self.assertEqual(fallback, {50: 3})
