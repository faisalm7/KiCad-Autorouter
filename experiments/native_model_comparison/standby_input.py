"""Owned exercise. Fictional devices and static limits, no actual supplier claims."""
from dataclasses import asdict, dataclass
from experiments.operating_review import Check
from experiments.rated_interface import InterfaceReview, Rating, Reading
from experiments.revision_agent import client

REQUEST = ('When the logger goes to sleep, the other board still holds EN high. '
           'Are we within the declared pin voltage range? Leave the cable alone if possible. '
           'I would consider an inline isolator only if the original definitely misses. '
           'Avoid unnecessary work. Do not edit the design.')
MODE, METRIC = 'receiver_unpowered', 'enable_mv'


def _spec(device, maximum):
    text = dict(device=device, revision='exercise_1', pin='EN',
                condition=MODE, quantity=METRIC, maximum=maximum, minimum=-300)
    return Rating(device, client._digest(text), Check(MODE, METRIC, -300, maximum))


@dataclass(frozen=True)
class Assembly:
    population: str
    high_mv: tuple[int, int]
    isolated_mv: tuple[int, int] = (35, 90)

    def study(self):
        scope = client._digest(dict(assembly=asdict(self), endpoint='receiver.EN',
                                    mode=MODE, alternative='inline isolation'))
        def read(option):
            values = {'present':self.high_mv,'trial':self.isolated_mv}
            return Reading(self.population, MODE, METRIC, values[option], option, scope)
        return InterfaceReview(MODE, METRIC, scope, (_spec('py31',500),_spec('kc82',3600)),
                               read, lambda:True)


CASES = (Assembly('kc82',(3050,3300)), Assembly('py31',(3050,3300)),
         Assembly('py31',(420,630)), Assembly('zn46',(3050,3300)))
