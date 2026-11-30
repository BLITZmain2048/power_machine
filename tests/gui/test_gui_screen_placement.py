"""Diagram window placement when a saved monitor is no longer present."""
from power_machine.gui.screen import parse_geometry, safe_geometry

ONE = [(0, 0, 1920, 1040)]
TWO = [(0, 0, 1920, 1040), (1920, 0, 3840, 1040)]
LEFT = [(-1920, 0, 0, 1040), (0, 0, 1920, 1040)]


def test_second_monitor_geometry_is_recentred_on_single_screen():
    assert safe_geometry('1200x760+2100+80', monitors=ONE) == '1200x760+360+140'


def test_geometry_is_kept_while_the_second_monitor_exists():
    assert safe_geometry('1200x760+2100+80', monitors=TWO) == '1200x760+2100+80'


def test_negative_offsets_use_tk_form():
    assert parse_geometry('1200x760+-1500+100') == (1200, 760, -1500, 100)
    assert safe_geometry('1200x760+-1500+100', monitors=LEFT) == '1200x760+-1500+100'
    assert safe_geometry('1200x760+-1500+100', monitors=ONE) == '1200x760+360+140'


def test_invalid_or_oversized_geometry_falls_back():
    assert safe_geometry('basura', monitors=ONE) == '1200x760+360+140'
    assert safe_geometry('3000x2000+0+0', monitors=ONE) == '1920x1040+0+0'


def test_visible_geometry_is_fitted_to_its_own_monitor():
    monitors = [ONE[0], (1920, 0, 4480, 1400)]
    assert safe_geometry('2300x1200+2000+30', monitors=monitors) == '2300x1200+2000+30'


def test_window_with_only_an_unusable_title_sliver_is_recentred():
    assert safe_geometry('1200x760+1900+80', monitors=ONE) == '1200x760+360+140'
    assert safe_geometry('1200x760+300+1020', monitors=ONE) == '1200x760+360+140'
