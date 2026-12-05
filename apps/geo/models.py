from django.db import models


class TerritorialLevel(models.Model):
    """
    Poziom w hierarchii terytorialnej (katalog).

    Używany przez urzędy do określenia, na jakim poziomie kandydat
    musi „zgadzać się” z okręgiem (np. kraj / województwo / gmina).
    Wartość `slug` odpowiada polu `TerritorialUnit.kind`.
    """

    name = models.CharField("nazwa", max_length=100)
    slug = models.SlugField("slug", max_length=40, unique=True)
    display_order = models.PositiveSmallIntegerField(
        "kolejność",
        default=0,
        help_text="Mniejsza wartość = szerszy zasięg (kraj=0, …, obwód=4).",
        db_index=True,
    )

    class Meta:
        verbose_name = "poziom terytorialny"
        verbose_name_plural = "poziomy terytorialne"
        ordering = ["display_order", "name"]

    def __str__(self) -> str:
        return self.name


class TerritorialUnit(models.Model):
    """
    Węzeł hierarchii administracyjno-wyborczej.

    Hierarchia (od najszerszego do najwęższego):
      kraj → województwo → powiat → gmina → obwód (precinct)

    Obwód wyborczy (`kind=precinct`) to podzbiór ulic/wsi pokrywający
    razem z innymi obwodami całą gminę. Komisja wyborcza jest przypisana
    do dokładnie jednego obwodu.

    Hierarchia jest dowolna (wynika wyłącznie z `parent`) — w innych
    krajach może być więcej lub mniej poziomów.
    """

    class Kind(models.TextChoices):
        COUNTRY = "country", "Kraj"
        VOIVODESHIP = "voivodeship", "Województwo"
        COUNTY = "county", "Powiat"
        DISTRICT = "district", "Okręg wyborczy (przestarzałe)"
        MUNICIPALITY = "municipality", "Gmina"
        PRECINCT = "precinct", "Obwód wyborczy"

    name = models.CharField("nazwa", max_length=200)
    slug = models.SlugField("slug", max_length=200, unique=True)
    kind = models.CharField("rodzaj", max_length=20, choices=Kind.choices)
    teryt = models.CharField(
        "TERYT",
        max_length=7,
        blank=True,
        db_index=True,
        help_text="Kod TERYT (2/4/6 cyfr) dla jednostek administracyjnych.",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="jednostka nadrzędna",
    )

    class Meta:
        verbose_name = "jednostka terytorialna"
        verbose_name_plural = "jednostki terytorialne"
        ordering = ["kind", "name"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.name}"

    def get_ancestors(self, *, include_self: bool = True) -> list["TerritorialUnit"]:
        """Lista od korzenia do tej jednostki (lub bez niej)."""
        chain: list[TerritorialUnit] = []
        current: TerritorialUnit | None = self if include_self else self.parent
        seen: set[int] = set()
        while current is not None and current.pk not in seen:
            chain.append(current)
            seen.add(current.pk)
            current = current.parent
        chain.reverse()
        return chain

    def polling_station(self) -> "PollingStation | None":
        """Komisja tego obwodu albo obwodu nadrzędnego (węzeł okręgu rady gminy)."""
        current: TerritorialUnit | None = self
        seen: set[int] = set()
        while current is not None and current.pk not in seen:
            seen.add(current.pk)
            station = current.polling_stations.order_by("number", "pk").first()
            if station is not None:
                return station
            if current.kind != self.Kind.PRECINCT:
                return None
            current = current.parent
        return None


class PollingStation(models.Model):
    """
    Komisja wyborcza — przypisana do dokładnie jednego obwodu wyborczego.

    Hierarchia uprawnień wynika wyłącznie z drzewa `parent` obwodu:
    obwód → gmina → powiat → województwo → kraj.
    """

    name = models.CharField("nazwa", max_length=200)
    code = models.CharField("kod", max_length=64, unique=True)
    number = models.PositiveIntegerField(
        "numer komisji",
        null=True,
        blank=True,
        db_index=True,
        help_text="Numer obwodu głosowania (np. z PKW).",
    )
    precinct = models.ForeignKey(
        TerritorialUnit,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="polling_stations",
        verbose_name="obwód wyborczy",
        limit_choices_to={"kind": TerritorialUnit.Kind.PRECINCT},
        help_text="Obwód wyborczy (węzeł w hierarchii), do którego należy komisja.",
    )
    address = models.CharField("adres", max_length=300)
    streets_served = models.TextField(
        "obsługiwane ulice",
        blank=True,
        help_text="Opis ulic / granic obwodu obsługiwanych przez komisję.",
    )

    class Meta:
        verbose_name = "komisja wyborcza"
        verbose_name_plural = "komisje wyborcze"
        ordering = ["number", "name"]

    def __str__(self) -> str:
        if self.number is not None:
            return f"Nr {self.number} — {self.name}"
        return f"{self.code} — {self.name}"

    def ancestor_unit_ids(self) -> list[int]:
        """
        IDs całego łańcucha jednostek od obwodu do korzenia (włącznie).
        Używane przez eligibility — okręg jest osiągalny, gdy jeden
        z jego territorial_units leży na tej ścieżce.
        """
        return [u.pk for u in self.precinct.get_ancestors(include_self=True)]
