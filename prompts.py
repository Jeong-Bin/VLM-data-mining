"""날씨/주행 조건 4축(--weather) 프롬프트 조각.

처음에는 축마다 "이미지 한 장 + 정수 하나 + 문장 하나"를 따로 묻는 단독
프롬프트였다. 클립 모드에 그대로 붙이면 한 클립에 모델을 5번 더 부르게 되어
비용이 6배가 되므로, 같은 기준을 nuReasoning JSON 한 번에 얹는 형태로 옮겼다.
"""
# 축 순서는 시각화/집계 표의 행 순서이기도 하다.
WEATHER_MIN, WEATHER_MAX = 0, 4

# (JSON 키, 화면에 쓸 이름). 전체 난이도(driving_difficulty)는 더 이상 모델에게
# 묻지 않는다 - 요인 4개와 따로 매기게 하면 서로 모순되는 답이 나오고(네 요인이
# 0인데 전체가 3인 식), 어떤 가중치가 옳은지도 근거가 없었다. 필요하면 요인
# 값으로 나중에 계산한다.
WEATHER_FACTORS = [
    ("illumination", "Illumination"),
    ("precipitation", "Precipitation"),
    ("road_surface", "Road_surface"),
    ("atmospheric_obscurants", "Atmospheric_obscurants"),
]
# 집계/시각화가 도는 축 = 요인 4개. 전체 난이도는 빠졌다(위 주석).
WEATHER_AXES = list(WEATHER_FACTORS)


# 각 축의 0~4 눈금. 한쪽만 고치는 일이 없도록 여기 한 곳에만 적는다.
WEATHER_SCALES = {
    "illumination": (
        "   0 = full daylight, evenly lit, scene clearly readable everywhere\n"
        "   1 = overcast or flat daylight; reduced contrast but full visibility, or a brief moment shading caused by an overpass\n"
        "   2 = twilight (dusk/dawn) or well-lit night with dense street lighting or city Lights, or tunnel, or strong contrast caused by backlighting\n"
        "   3 = night with partial or dim street lights, or the street lights make the road visible but the surrounding areas are dark\n"
        "   4 = only the ego-vehicle's headlights illuminate the road, or near-total darkness (unlit road) where much of the scene is not resolvable"),
    "precipitation": (
        "   0 = none / clear\n"
        "   1 = drizzle or very light rain or snowfall; occasional drops on lens\n"
        "   2 = moderate rain or snowfall, raindrops or snow partially obscuring the camera\n"
        "   3 = heavy rain or snowfall, raindrops or snow largely obscuring the camera\n"
        "   4 = visibility is severely restricted because the camera is completely covered by raindrops or snow"),
    "road_surface": (
        "   0 = dry and clean\n"
        "   1 = damp, no standing water, or snow only off the roadway, dusty but flat road\n"
        "   2 = surface of soil and gravel; or clearly wet and reflective; light spray; or thin snow on the roadway but lane markings still discernible\n"
        "   3 = standing water, puddles, slush, or snow covers most of the roadway or the lane markings are faint, or very rough due to mud or coarse gravel\n"
        "   4 = deep snow-covered, icy, or flooded; lane markings entirely obscured"),
    "atmospheric_obscurants": (
        "   0 = clear, long sight line\n"
        "   1 = slight fog/haze\n"
        "   2 = moderate fog/haze/spray; distant objects blurred\n"
        "   3 = dense fog/spray; only the near field visible\n"
        "   4 = very dense; minimal visibility beyond the immediate foreground"),
}

# WEATHER_SCALES 의 한국어판. [NAS 라벨링] 탭에서 사람이 읽는 번역이고 모델
# 프롬프트에는 들어가지 않는다. 위 눈금을 고치면 여기도 같이 고친다.
WEATHER_SCALES_KOR = {
    "illumination": (
        "   0 = 완전한 주간, 고르게 밝고 장면 전체가 선명하게 보임\n"
        "   1 = 흐리거나 밋밋한 주간 빛; 대비는 낮지만 시야는 온전함, 또는 고가도로로 인해 잠깐 그늘이 짐\n"
        "   2 = 황혼(해질녘/새벽), 또는 가로등이나 도시 불빛이 촘촘해 밝은 야간, 또는 터널, 또는 역광으로 인한 강한 명암 대비\n"
        "   3 = 가로등이 일부만 있거나 어두운 야간, 또는 가로등으로 도로는 보이지만 주변은 어두움\n"
        "   4 = 자차 전조등만 도로를 비춤, 또는 거의 완전한 어둠(조명 없는 도로)이라 장면 대부분을 식별할 수 없음"),
    "precipitation": (
        "   0 = 없음 / 맑음\n"
        "   1 = 이슬비 또는 아주 약한 비나 눈; 렌즈에 가끔 물방울이 맺힘\n"
        "   2 = 보통 세기의 비나 눈; 빗방울이나 눈이 카메라를 일부 가림\n"
        "   3 = 강한 비나 눈; 빗방울이나 눈이 카메라를 대부분 가림\n"
        "   4 = 빗방울이나 눈이 카메라를 완전히 덮어 시야가 심하게 제한됨"),
    "road_surface": (
        "   0 = 건조하고 깨끗함\n"
        "   1 = 축축하지만 고인 물은 없음, 또는 눈이 차도 밖에만 있음, 또는 먼지가 있지만 평탄한 도로\n"
        "   2 = 흙과 자갈 노면; 또는 확연히 젖어 빛이 반사됨; 물보라가 약간 튐; 또는 차도에 눈이 얇게 쌓였지만 차선은 구분됨\n"
        "   3 = 고인 물, 웅덩이, 진창눈, 또는 눈이 차도 대부분을 덮거나 차선이 희미함, 또는 진흙이나 굵은 자갈로 매우 거침\n"
        "   4 = 눈이 깊게 쌓였거나, 빙판이거나, 침수됨; 차선이 완전히 가려짐"),
    "atmospheric_obscurants": (
        "   0 = 맑고 먼 곳까지 보임\n"
        "   1 = 옅은 안개/연무\n"
        "   2 = 보통 수준의 안개/연무/물보라; 먼 물체가 흐릿함\n"
        "   3 = 짙은 안개/물보라; 가까운 곳만 보임\n"
        "   4 = 매우 짙음; 바로 앞 너머로는 거의 보이지 않음"),
}

# 각 요인에서 "무엇만 보라"는 한정. 축끼리 서로 번지는 것을 막는 유일한 장치다.
WEATHER_ONLY = {
    "illumination": "ambient light / time of day only - not weather or road state",
    "precipitation": "falling precipitation only - not ambient light, road surface, or fog",
    "road_surface": "the road surface state only - not the falling weather or sky",
    "atmospheric_obscurants": "airborne fog/haze/spray only - not darkness or rain intensity",
}


def weather_block() -> str:
    """nuReasoning 프롬프트에 얹을 난이도 단계 본문.

    요인 4개만 묻는다. 전체 난이도는 빼기로 했다 - 요인과
    따로 매기게 하면 모델이 둘을 무관하게 찍어 모순된 답이 나왔고(네 요인이
    모두 0인데 전체가 3인 식), 요인을 가중합할 옳은 식도 근거가 없었다.
    넷 중 가장 나쁜 것이 지배하는 장면(짙은 안개)과 여럿이 겹쳐야 어려워지는
    장면(야간 + 젖은 노면)이 섞여 있어 한 식으로 누르기 어렵다. 전체 난이도가
    필요해지면 요인 값에서 계산한다.
    """
    factors = "\n".join(
        fill(P_WEATHER_FACTOR, name=name, key=key, only=WEATHER_ONLY[key],
             scale=WEATHER_SCALES[key])
        for key, name in WEATHER_FACTORS)
    return fill(P_WEATHER_BLOCK, wmin=WEATHER_MIN, wmax=WEATHER_MAX,
                factors=factors)


# --weather-tags: 비/눈/안개 태그. 라벨 파일의 "rain_snow_fog" 와 같은 세 낱말만
# 쓴다(nas_labeling.RSF 와 같은 순서).
#
# 4축 점수 "뒤"에, JSON 맨 끝 칸으로 묻는다. JSON 필드 순서가 곧 생성 순서라
# 태그 답이 앞의 클래스/점수/날씨 4축 생성에 끼어들지 않는다 - 바뀌는 것은
# 이 지시문이 늘어난 입력뿐이다. 태그를 점수 앞에 두면 점수의 근거로 쓰이는
# 대신 태그 오류가 점수로 번진다; 지금은 기존 추론을 흔들지 않는 쪽을 택했다.
#
# snow 는 내리는 눈뿐 아니라 쌓인 눈도 포함한다 - GT 의 snow 클립 26개 중 13개가
# precipitation 0(쌓이기만 한 눈)이다. rain 은 내리는 비만 - GT 에서 rain
# 태그 44개 중 precipitation 0 은 1개뿐이고, 젖은 노면만 있는 클립에는 태그가
# 없다.
WEATHER_TAGS = ("rain", "snow", "fog")


def weather_tags_block() -> str:
    """날씨 단계 끝에 붙일 태그 지시문."""
    return P_WEATHER_TAGS


def weather_tags_field() -> str:
    """JSON 틀의 태그 칸 한 줄(맨 끝 칸)."""
    words = ", ".join(f'"{t}"' for t in WEATHER_TAGS)
    return f' "rain_snow_fog": [<zero or more of {words}>],\n'


# ===========================================================================
# 프롬프트 템플릿 - VLM 에 들어가는 문장
# ===========================================================================
# GUI [프롬프트] 탭이 이 파일의 P_* 상수를 읽고 고쳐 쓴다(prompt_registry.py).
# 상수 하나가 화면의 항목 하나다. 문장은 여기서만 고치고, 조립 순서와 조건
# (어느 옵션에서 어느 문장이 들어가는가)은 edge_case_mining.py 등의 코드가 정한다.
#
# {name} 은 자리표시자다. fill() 이 아는 이름만 채우고 나머지 중괄호는 그대로
# 두므로 JSON 예시의 {"..."} 는 이스케이프하지 않는다. 자리표시자를 지우거나
# 새로 만들면 조립 결과가 깨지므로 GUI 가 저장 전에 막는다.
#
# 이 상수들을 고치면 prompt_sha 가 바뀐다 - 그 전에 시작한 실행은 --resume 으로
# 이어받을 수 없다(설정이 다른 실행이 한 CSV 에 섞이지 않게).
import re as _re

_PLACEHOLDER = _re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def fill(template: str, **values) -> str:
    """template 의 {이름} 을 values 로 채운다. 모르는 이름은 그대로 둔다.

    str.format 을 쓰지 않는 이유: 프롬프트에 JSON 예시({"observation": ...})가
    많아 format 이면 모든 중괄호를 {{ }} 로 써야 하고, 그러면 GUI 에서 읽고
    고치기 어렵다. 한 번에 치환하므로 채워 넣은 값 안의 {..} 는 다시 건드리지
    않는다(모델이 쓴 서술을 넣어도 안전).
    """
    return _PLACEHOLDER.sub(
        lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0),
        template)


def placeholders(template: str) -> list:
    """template 에 든 자리표시자 이름(등장 순서, 중복 제거)."""
    return list(dict.fromkeys(_PLACEHOLDER.findall(template)))


# --- 도입부 (edge_case_mining.clip_intro) ----------------------------------
P_INTRO_VIDEO = """You are an autonomous-driving scene analyst. You are shown a
{span}-second video from the vehicle's {camera} camera, sampled at about
{fps} frame per second. Each frame is tagged with its timestamp, and the LAST
frame is the most recent moment. Read it as a sequence: what changes over time
tells you how the scene and the ego-vehicle evolved."""

P_INTRO_IMAGES = """You are an autonomous-driving scene analyst. You are shown {what}.
The LAST image is the most recent moment. Read them as a sequence: what changes
from one image to the next tells you how the scene and the ego-vehicle evolved."""

P_INTRO_WHAT_ONE_VIEW = ("{n_frames} images from the vehicle's {camera} camera, "
                         "in time order, about {gap} second apart, covering "
                         "roughly {span} seconds of driving")

P_INTRO_WHAT_VIEWS = ("{n_frames} images in time order from {n_views} "
                      "synchronized camera views, about {gap} second apart per "
                      "view, covering roughly {span} seconds of driving")

# --- 과제 설명과 클래스 메뉴 (build_nureasoning_prompt) --------------------
P_TASK = """{intro}
{fact_block}
Your job is to decide whether this clip contains any edge-case element - a rare
or unusual road situation - and to name which of the types below it matches.
{job_note}

SCENARIO TYPES:
{class_menu}

List EVERY type you can actually see. What decides whether an element counts is
the type's description and its "NOT this class" lines - never whether the
ego-vehicle reacted to it. An element the ego-vehicle drove past without slowing
or steering can still count{influence_ref}. If you see no unusual element at all, return
an empty list.

Work through these steps in order:
{steps}
{answer}"""

P_JOB_NOTE_SCORED = ("Whether an element counts never depends on how difficult "
                     "it made the\ndriving - that is scored separately, after "
                     "the types are named.")

P_JOB_NOTE_UNSCORED = "You are NOT rating how difficult or how valuable the clip is."

P_INFLUENCE_REF = "; how much it changed the driving is scored\nseparately in step 5"

# --- 자차 주행 정보 --------------------------------------------------------
P_FACT_BLOCK = """
HOW THE EGO-VEHICLE'S BEHAVIOUR CHANGED (measured from vehicle sensors, not a
guess - use this for step 2 and for the scores in step 5):
{behavior_facts}
"""

P_BEHAVIOR_HINT = """
   The measured ego behaviour above says what the vehicle did, not
   why. Slowing or stopping is routine (signals, junctions, queues),
   so treat it as evidence only when the video shows what caused it."""

# --- 추론 단계 -------------------------------------------------------------
P_STEP1 = """1. Scene Description: the road environment and the visible agents or objects.
   Do not describe lighting or weather."""

P_STEP1_TIMELINE = """1. Scene Description: walk through the clip in time order. A 20-second clip
   often passes through more than one distinct situation, so describe them
   one at a time with the rough timestamp of each, rather than blending the
   whole clip into a single summary - for example "0-6 s: crossing a railroad;
   8-20 s: a pedestrian steps into the lane between parked cars". Cover the
   road environment and the visible agents or objects in each. If a stretch
   has nothing worth noting, say so instead of inventing something.
   Do not describe lighting or weather."""

P_STEP2 = """2. Ego Behaviour Summary: the ego-vehicle's speed profile, lateral behaviour,
   and right-of-way behaviour. State explicitly whether its behaviour is
   unchanged/typical."""

P_STEP3 = """3. Unusual Elements: list every unusual element."""

P_STEP3_TIMELINE = """3. Unusual Elements: go back over every situation you listed in step 1
   and check each one against the scenario types. An element that appears in
   only part of the clip counts exactly as much as one that lasts throughout,
   so a type you named in step 1 must not disappear here. List every unusual
   element."""

P_STEP3_ROAD = """
   The road itself counts as an element when its surface is unusual - an
   unpaved, dirt or gravel road is listed here like any object."""

P_STEP4 = """{step_no}. Scenario Types: name every scenario type from the list above that
   matches an element in step 3, copying the names EXACTLY. An element that a
   type's "NOT this class" lines exclude is not named. If none matches,
   give an empty list.
"""

P_STEP5 = """{step_no}. Difficulty Scores: give {who}
   one score from 0 to 4 for how much the types of that group made driving
   harder for the ego-vehicle in this clip. A group none of whose types you named in step
   {prev_step} scores 0; a group whose types you named scores at least 1.
   Score what each element is DOING, never its name alone - the same object is
   routine or serious depending on what it is doing and where it is.
   Score the element, or the situation, that made driving hardest. A single
   element can earn any score, up to 4 - the number of elements never sets the
   score by itself. When there are several, never average them: a harmless one
   never lowers the score. Several elements count together only when the
   vehicle had to deal with them at the same moment - weaving through a crowd,
   say - and then that situation is scored as one. An element that its type's
   "NOT this class" lines exclude never sets the score.
   These scores are INDEPENDENT of weather, lighting, or road/atmospheric
   conditions - rain, nighttime, fog, or a wet road do not by themselves raise
   any score. Score what actually happened in the scene, not how hard the
   conditions were to drive in.
   Before each score, give its reason: name the type that decided it and say
   what that element did, or what the situation was, that earned the score.
   Use the scale listed for each group:
{rubric_body}{behavior_hint}
"""

P_STEP6_SCORED = """{step_no}. Hazard Timing: for each type you named in step 4, split the time its
   element was in the clip into stretches, and score each stretch from 0 to 4
   on the scale of step 5 - how much that element made driving harder for the
   ego-vehicle during that stretch. Start a new stretch wherever the score
   changes; each stretch lasts at least 1 second, and its length is otherwise
   up to you. No stretch scores higher than the score its group got in step 5.{own_scale}
   Read the times from the timestamps of the video, in seconds from its start.
   If you named no type, give an empty object.
"""

P_STEP6_UNSCORED = """{step_no}. Hazard Timing: for each type you named in step 4, give when its element
   was a hazard to the ego-vehicle - the stretch of the clip in which it was
   in or coming into the vehicle's way, or otherwise made driving harder. Read
   the times from the timestamps of the video, in seconds from its start, and
   give one or more [start, end] spans per type. If the element never made
   driving harder, give the stretch in which it stood out most. If you named
   no type, give an empty object.
"""

P_OWN_SCALE_SPAN = (" Score {name} stretches on the {name} scale ({scale}) instead, "
                    "never higher than the {name} score in step 5.")

P_STEP7 = """{step_no}. Weather: how hard the driving CONDITIONS are, judged
   independently of the edge-case decision above - an ordinary clip in heavy rain
   still scores high, and a rare event on a clear day does not.
"""

# --- 날씨 (weather_block / weather_tags_block) ------------------------------
P_WEATHER_BLOCK = """   Rate the driving conditions of this scene on an integer scale from
   {wmin} to {wmax}. Rate each factor on its own, judging ONLY what that
   factor names and ignoring the others:
{factors}
   Give each rating one short sentence saying what you saw that justifies it.
   Name only the condition you actually saw - do not copy the wording of a
   level when it does not describe this scene.
   These ratings describe conditions, not edge-cases: a clear empty road at
   noon is {wmin} everywhere, and rating it so is the correct answer.
"""

P_WEATHER_FACTOR = "   {name} ({key}) - judge {only}:\n{scale}"

P_WEATHER_TAGS = """   Last, tag which of rain, snow and fog appear anywhere in the clip, using
   only these three words: "rain" for rain falling, "snow" for snow falling or
   snow lying on or beside the road, "fog" for fog or mist that limits how far
   you can see. Give an empty list when none of them appears.
"""

# --- JSON 응답 양식 --------------------------------------------------------
# 칸 이름(키)은 파서가 읽는 이름이라 고치지 않는다. <...> 안의 안내문만 고친다.
P_ANSWER = """Respond with ONLY a JSON object, no other text:
{"observation": "{observation_field}",
 "ego_behavior": "<how the ego-vehicle is behaving and whether it changed>",
 "unusual_elements": "{elements_field}",
 "scenario_types": ["<exact scenario type name>", ...],
{fields}}"""

P_OBSERVATION_FIELD = "<scene description, one or two sentences>"

P_OBSERVATION_FIELD_TIMELINE = ("<the clip in time order, each situation with "
                                "its rough timestamp>")

P_ELEMENTS_FIELD = "<each unusual element>"

P_GROUP_REASON = ("which {group} type decided the score, and what it did or what "
                  "the situation was")

P_CLASS_REASON = "what about the {name} decided the score"

P_WEATHER_REASON = "one short sentence for {name}"

# --- 날씨만 추론 (--weather-only) ------------------------------------------
P_WEATHER_ONLY_TASK = """{intro}

Your job is to rate the DRIVING CONDITIONS of this clip - the light, the
weather, and the state of the road surface. You are not looking for unusual
events or rare situations, and nothing in this task depends on whether the
scene is ordinary: most clips are ordinary, and an ordinary clip in good
conditions should be rated {wmin} on every axis.

Work through these steps in order:
1. Condition Description: describe what the scene looks like in terms of
   lighting, weather and road surface - time of day, how well lit the scene is,
   whether anything is falling (rain or snow), whether the road is dry, wet,
   snow-covered or unpaved, and how far you can see through the air. Describe
   only what you can actually see; if something is not visible, say so rather
   than guessing.
2. Weather: rate each factor from what you described in step 1.
{weather_block}{tags_block}
Respond with ONLY a JSON object, no other text:
{"observation": "<what the lighting, weather and road surface look like>",
{fields}}"""

# --- 기준표 머리 (constrained_tier.group_rubric_blocks) ---------------------
P_OWN_RUBRIC_NOTE = ("{name} is scored only on this scale, in its own field - it "
                     "never raises the {group} score above.")

# --- 이어 묻기: 위험 구간 (--time-spans followup) ---------------------------
P_FOLLOWUP_SCORED = """For each scenario type you named in "scenario_types", split the time its
element was in the clip into stretches, and score each stretch from 0 to 4 on
the scale of step 5 - how much that element made driving harder for the
ego-vehicle during that stretch. Start a new stretch wherever the score
changes; each stretch lasts at least 1 second, and its length is otherwise up
to you. No stretch scores higher than the score its group got in step 5.{own_scale} Read
the times from the timestamps of the video, in seconds from its start.

Respond with ONLY a JSON object, no other text:
{"time_spans": {"<exact scenario type name>": [[<start seconds>, <end seconds>, <score 0-4>], ...], ...}}"""

P_FOLLOWUP_UNSCORED = """For each scenario type you named in "scenario_types", give when its element
was a hazard to the ego-vehicle - the stretch of the clip in which it was in or
coming into the vehicle's way, or otherwise made driving harder. Read the times
from the timestamps of the video, in seconds from its start, and give one or
more [start, end] spans per type. If the element never made driving harder,
give the stretch in which it stood out most.

Respond with ONLY a JSON object, no other text:
{"time_spans": {"<exact scenario type name>": [[<start seconds>, <end seconds>], ...], ...}}"""

# --- 2차 확인: 놓친 클래스 재질의 (recheck_missed.build_question) -----------
P_RECHECK = """{intro}
{facts}
An earlier look at this clip described it as: "{observation}"

Check ONE scenario type only:
{entry}

Does this clip contain an element that counts as this type? Decide only by the
type's description and its "NOT this class" lines - never by whether the
ego-vehicle reacted to it. If it counts, also score how much it made driving
harder for the ego-vehicle ({group} - {title}):
{scale}
Slowing or stopping is routine (signals, junctions, queues), so treat the
ego-vehicle's own braking as evidence only when the video shows what caused it.

Respond with ONLY a JSON object, no other text:
{"reason": "<what you see of this type and what it did>",
 "present": <true or false>,
 "score": <integer {present} if present, otherwise 0>}"""

P_RECHECK_TIMING_SCORED = """If present is true, split the time the element was in the clip into stretches.
Score each stretch from 0 to 4 using the same scale as the clip score above.
Start a new stretch when the risk score changes. Each stretch lasts at least
1 second, and no stretch may score higher than the clip score you gave.
Read the video timestamps in seconds from its start. In the same JSON answer,
add "time_spans": {"{name}": [[<start seconds>, <end seconds>, <score 0-4>], ...]}.
If present is false, return an empty object in "time_spans"."""

P_RECHECK_TIMING_UNSCORED = """If present is true, give the stretches when the element was in or coming
into the ego-vehicle's way, or otherwise made driving harder. If it never
made driving harder, give the stretch in which it stood out most.
Read the video timestamps in seconds from its start. In the same JSON answer,
add "time_spans": {"{name}": [[<start seconds>, <end seconds>], ...]}.
If present is false, return an empty object in "time_spans"."""

P_RECHECK_FACTS = ("\nHOW THE EGO-VEHICLE'S BEHAVIOUR CHANGED (measured from vehicle "
                   "sensors, not a guess):\n{behavior}\n")
