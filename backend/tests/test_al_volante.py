"""Al volante: texto para oír (sin markdown, unidades enteras), instrucciones de voz y resumen corto."""
from meteoguilda import al_volante


def test_para_voz_quita_markdown_y_dice_unidades():
    t = al_volante.para_voz("**Rachas de 60 km/h** a las 17:00.\n- Pon el 92.1 MHz\n[AEMET](https://aemet.es) avisa: 3 mm y 12°")
    assert "**" not in t and "http" not in t and "- " not in t
    assert "kilómetros por hora" in t and "megahercios" in t and "litros" in t and "12 grados" in t and "AEMET" in t


def test_para_voz_corta_en_frase():
    t = al_volante.para_voz("Frase uno bastante larga para probar. " * 30, max_chars=120)
    assert len(t) <= 121 and t.endswith(".")


def test_instrucciones_solo_en_voz_y_con_coche():
    assert al_volante.instrucciones_voz(None, None) == "" and al_volante.instrucciones_voz("texto", None) == ""
    c = al_volante.CocheCtx(radio="Catalunya Ràdio", ruta="Premià → Garòs", mhz=102.8, siguiente_mhz=93.1, siguiente_km=12)
    t = al_volante.instrucciones_voz("coche", c)
    assert "CONDUCE" in t and "Catalunya Ràdio en 102.8 MHz" in t and "93.1 MHz dentro de 12 km" in t


def test_resumen_compone_frase():
    salida = {"nivel": "atencion", "temp_c": 11.4, "racha_kmh": 64, "lluvia": {"ahora": False, "empieza": "17:30"},
              "avisos": [{"color": "amarillo", "evento": "Vientos"}]}
    r = al_volante.componer_resumen(salida, {"frase": "RAC1: pon el 87.7."})
    assert r["frase"] == ("Lluvia hacia las 17:30. Rachas de 64 kilómetros por hora. Aviso amarillo por vientos. 11 grados. RAC1: pon el 87.7.")
    assert al_volante.componer_resumen(None, None)["frase"] == "Sin datos ahora."
