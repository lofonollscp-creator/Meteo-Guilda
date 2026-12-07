"""Cambios en radios favoritas: qué favorito toca cada cambio y la frase del aviso."""
from meteoguilda import radio_cambios


def test_afecta_por_nombre_de_radio_y_por_centro():
    alta = radio_cambios.de_parche("alta", {"radio": "France Inter", "mhz": 92.1, "sitio": "BORDEAUX - BOULIAC", "lat": 44.8, "lon": -0.52})
    assert radio_cambios.afecta({"tipo": "radio", "ref": "france inter"}, alta)
    assert not radio_cambios.afecta({"tipo": "radio", "ref": "FIP"}, alta)
    assert radio_cambios.afecta({"tipo": "emisora", "ref": "fr:44.800,-0.520"}, alta)
    assert not radio_cambios.afecta({"tipo": "repetidor", "ref": "12"}, alta)


def test_alias_rne():
    c = {"tipo": "nombre", "radio": "Radio Nacional", "mhz": 88.2, "sitio_id": "es:1"}
    assert radio_cambios.afecta({"tipo": "radio", "ref": "RNE"}, c)


def test_frase():
    c = radio_cambios.de_parche("baja", {"radio": "FIP", "mhz": 105.1, "sitio": "x"})
    assert radio_cambios._frase(c).startswith("− FIP 105.1 MHz")
    assert "DAB+ 11A" in radio_cambios._frase({"tipo": "alta", "radio": "Mouv", "bloque": "11A"})


def test_sin_favoritos_no_avisa():
    assert radio_cambios.avisar([]) == 0
