import math
import unittest

from yp_common.search_area import calculate_search_area_waypoints


class SearchAreaTests(unittest.TestCase):
    def test_patterns_stay_inside_rectangle(self):
        for pattern in ("spiral", "lawnmower"):
            for bearing in (0, 37, 90, 135):
                with self.subTest(pattern=pattern, bearing=bearing):
                    points = calculate_search_area_waypoints(38.9, -76.4, 38.902, -76.396, 20, 30, pattern, bearing)
                    self.assertGreaterEqual(len(points), 2)
                    for lat, lon, alt in points:
                        self.assertLessEqual(38.9 - 1e-10, lat)
                        self.assertLessEqual(lat, 38.902 + 1e-10)
                        self.assertLessEqual(-76.4 - 1e-10, lon)
                        self.assertLessEqual(lon, -76.396 + 1e-10)
                        self.assertEqual(alt, 30)

    def test_lawnmower_bearing_and_spacing(self):
        points = calculate_search_area_waypoints(0, 0, 0.002, 0.003, 20, 15, "lawnmower", 45)
        north = points[1][0] - points[0][0]
        east = points[1][1] - points[0][1]
        self.assertAlmostEqual(math.degrees(math.atan2(east, north)), 45, places=4)
        normal_distance = abs((points[2][1] - points[0][1]) - (points[2][0] - points[0][0])) * 111319.49 / math.sqrt(2)
        self.assertLessEqual(normal_distance, 20.001)

    def test_invalid_or_excessive_area_is_rejected(self):
        for bounds, swath, pattern in [((0, 0, 0, 1), 20, "spiral"), ((0, 0, 1, 1), 0, "spiral"), ((0, 0, 1, 1), 1, "lawnmower"), ((0, 0, 1, 1), 20, "other")]:
            with self.subTest(bounds=bounds, swath=swath, pattern=pattern):
                with self.assertRaises(ValueError):
                    calculate_search_area_waypoints(*bounds, swath, 30, pattern)

    def test_spiral_turns_follow_rectangle_edges(self):
        points = calculate_search_area_waypoints(0, 0, 0.002, 0.003, 20, 15, "spiral")
        for first, second in zip(points, points[1:]):
            self.assertTrue(abs(first[0] - second[0]) < 1e-12 or abs(first[1] - second[1]) < 1e-12)


if __name__ == "__main__":
    unittest.main()