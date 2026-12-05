"""Standard requirement profiles built from published tables (Nov 2026).

Every profile carries its source. Nothing here is invented: where a source did not give a number, the line is left
without a limit (an indicator) and the profile note says so. Values are meant to be REVIEWED and edited, then saved.

Conventions (owner decisions, Nov 2026):
  * Amino acids are SID. Energy-linked amino acid targets are written as SID Lys : ME (g/Mcal), the other amino acids
    as % of SID Lys.
  * Ca and P are evaluated per kg DRY MATTER. Published poultry/pig numbers are as-fed, so they are converted at a
    reference feed dry matter of REF_DM (88 %). Change REF_DM here if your feeds are drier or wetter.
  * Ca : P ratios use AVAILABLE P. Total P is an indicator for the phytase decision.
"""
REF_DM = 88.0


def L(code, per='asfed', scale=1, mn=None, mx=None):
    return (code, per, scale, mn, mx)


def dm(v):                      # as-fed % -> % of dry matter at the reference DM
    return round(v / (REF_DM / 100.0), 3)


def lys_me(lys_pct, me_kcal):   # SID Lys % at a given ME -> g per Mcal ME
    return round(lys_pct * 10000.0 / me_kcal, 3)


def _ratio_lines(aa, lys):
    names = {'met': 'SID_MET', 'mc': 'SID_MC', 'thr': 'SID_THR', 'trp': 'SID_TRP', 'arg': 'SID_ARG',
             'val': 'SID_VAL', 'ile': 'SID_ILE', 'leu': 'SID_LEU'}
    return [L(names[k], 'SID_LYS', 100, round(100.0 * v / lys, 1)) for k, v in aa.items()]


# --------------------------------------------------------------------------- Cobb 500 broilers
COBB_SRC = 'Cobb500 Broiler Performance & Nutrition Supplement 2022, p8 (medium/large birds). SID AA, AMEn.'
COBB = [  # name, ME kcal/kg, SID Lys %, ratios (Lys=100), Ca %, avP %, linoleic %
    ('Starter (0-12 d)', 2900, 1.26, dict(met=38, mc=75, trp=16, thr=68, arg=108, val=76, ile=64, leu=110), 0.96, 0.58, 1.20),
    ('Grower 1 (13-28 d)', 2950, 1.16, dict(met=40, mc=76, trp=16, thr=67, arg=108, val=76, ile=64, leu=110), 0.80, 0.40, 1.20),
    ('Grower 2 (29-39 d)', 3050, 1.06, dict(met=41, mc=77, trp=18, thr=66, arg=109, val=76, ile=65, leu=110), 0.74, 0.37, 1.00),
    ('Finisher 1 (40-49 d)', 3100, 0.96, dict(met=41, mc=77, trp=18, thr=65, arg=109, val=77, ile=66, leu=110), 0.72, 0.36, 1.00),
    ('Finisher 2 (50+ d)', 3150, 0.86, dict(met=41, mc=77, trp=18, thr=65, arg=110, val=78, ile=66, leu=110), 0.68, 0.34, 1.00),
]


def _cobb():
    out = []
    for stage, me, lys, ratios, ca, avp, la in COBB:
        lines = [L('ME_KCAL', 'asfed', 1, me), L('SID_LYS', 'ME_KCAL', 10000, lys_me(lys, me))]
        lines += [L(c, 'SID_LYS', 100, v) for c, v in
                  [(n, ratios[k]) for k, n in (('met', 'SID_MET'), ('mc', 'SID_MC'), ('trp', 'SID_TRP'), ('thr', 'SID_THR'),
                                                ('arg', 'SID_ARG'), ('val', 'SID_VAL'), ('ile', 'SID_ILE'), ('leu', 'SID_LEU'))]]
        lines += [L('CA', 'dm', 1, dm(ca)), L('AVP', 'dm', 1, dm(avp)), L('TP', 'dm'), L('CA', 'AVP', 1),
                  L('NA', 'asfed', 1, 0.16, 0.23), L('CL', 'asfed', 1, 0.16, 0.30), L('K', 'asfed', 1, 0.60, 0.95),
                  L('LA', 'asfed', 1, la), L('CP', 'asfed')]
        out.append(dict(name=f'Cobb 500 - {stage}', species='poultry', stage=stage, source=COBB_SRC,
                        notes=f'SID Lys {lys}% at {me} kcal/kg AMEn = {lys_me(lys, me)} g/Mcal. Ca {ca}% / avP {avp}% as-fed '
                              f'converted to DM at {REF_DM:g}%. CP is an indicator (guide gives a range).', lines=lines))
    return out


# --------------------------------------------------------------------------- Hy-Line W-36 (white layer)
HL_REAR_SRC = ('Hy-Line W-36 Commercial Management Guide (current edition: SID value of each SID/total pair; ME ranges, Na, Cl, '
               'linoleic from the 2011 edition). hyline.com')
HL_REAR = [  # name, ME min, ME max, lys, met, mc, thr, Ca, avP, Na/Cl
    ('Starter 1 (0-3 wk)', 2811, 2922, 1.05, 0.47, 0.74, 0.69, 1.05, 0.48, 0.18),
    ('Starter 2 (4-6 wk)', 2811, 2922, 0.98, 0.44, 0.74, 0.66, 1.00, 0.47, 0.17),
    ('Grower (7-12 wk)', 2789, 2900, 0.88, 0.40, 0.67, 0.60, 0.95, 0.45, 0.17),
    ('Developer (13-15 wk)', 2712, 2822, 0.76, 0.36, 0.59, 0.52, 0.90, 0.40, 0.18),
    ('Pre-lay (16 wk to first egg)', 2734, 2933, 0.78, 0.38, 0.66, 0.55, 2.50, 0.43, 0.18),
]
HL_PROD_SRC = ('Hy-Line W-36 Management Guide, North America ed. 2020 (SID Lys, Ca and avP given per hen per day) and 2015 ed. '
               '(Met share). Assumed intake 100 g/hen/day.')
HL_INTAKE_G = 100.0
HL_PROD = [  # name, SID Lys mg/day, Ca g/day, avP mg/day
    ('Peaking (first egg to peak)', 800, 3.80, 490),
    ('Layer 2 (peak to 35 wk)', 770, 4.15, 480),
    ('Layer 3 (36-55 wk)', 740, 4.30, 465),
]


def _hyline():
    out = []
    for stage, me_lo, me_hi, lys, met, mc, thr, ca, avp, nacl in HL_REAR:
        lines = [L('ME_KCAL', 'asfed', 1, me_lo, me_hi), L('SID_LYS', 'ME_KCAL', 10000, lys_me(lys, me_lo))]
        lines += _ratio_lines(dict(met=met, mc=mc, thr=thr), lys)
        lines += [L('CA', 'dm', 1, dm(ca)), L('AVP', 'dm', 1, dm(avp)), L('TP', 'dm'), L('CA', 'AVP', 1),
                  L('NA', 'asfed', 1, nacl), L('CL', 'asfed', 1, nacl), L('LA', 'asfed', 1, 1.00), L('CP', 'asfed')]
        out.append(dict(name=f'Hy-Line W-36 - {stage}', species='poultry', stage=f'Rearing: {stage}', source=HL_REAR_SRC[:300],
                        notes=f'SID Lys {lys}% at {me_lo} kcal/kg = {lys_me(lys, me_lo)} g/Mcal. Ca/avP as-fed converted to DM at {REF_DM:g}%.',
                        lines=lines))
    for stage, lys_mg, ca_g, avp_mg in HL_PROD:
        lys = round(lys_mg / HL_INTAKE_G / 10.0, 3)     # mg/day per g/day = mg/g; /10 -> % of diet
        lines = [L('ME_KCAL', 'asfed'), L('SID_LYS', 'asfed', 1, lys), L('SID_MET', 'SID_LYS', 100, 49.0),
                 L('CA', 'dm', 1, dm(round(ca_g / HL_INTAKE_G * 100, 3))), L('AVP', 'dm', 1, dm(round(avp_mg / HL_INTAKE_G / 10, 3))),
                 L('TP', 'dm'), L('CA', 'AVP', 1), L('CP', 'asfed')]
        out.append(dict(name=f'Hy-Line W-36 - {stage}', species='poultry', stage=f'Laying: {stage}', source=HL_PROD_SRC[:300],
                        notes=(f'Per-day targets {lys_mg} mg SID Lys, {ca_g} g Ca, {avp_mg} mg avP at {HL_INTAKE_G:g} g/day intake; '
                               f'scale if your flock eats more/less. ME and other AAs not set: enter from your guide. Phase-to-age mapping is approximate.')[:300],
                        lines=lines))
    return out


# --------------------------------------------------------------------------- Pigs (NRC 2012)
PIG_SRC = 'NRC Nutrient Requirements of Swine 2012, via Merck Vet Manual table (ad lib, 90% DM, corn-soy). STTD P used as available P.'
PIG_GROW = [  # name, ME, SID Lys, total Lys, total Met, total M+C, total Thr, total Trp, Ca, STTD P, Na, Cl, K
    ('Weaner 5-7 kg', 3400, 1.50, 1.70, 0.49, 0.96, 1.05, 0.28, 0.85, 0.45, 0.40, 0.50, 0.30),
    ('Weaner 7-11 kg', 3400, 1.35, 1.53, 0.44, 0.87, 0.95, 0.25, 0.80, 0.40, 0.35, 0.45, 0.28),
    ('Weaner 11-25 kg', 3350, 1.23, 1.40, 0.40, 0.79, 0.87, 0.23, 0.70, 0.33, 0.28, 0.32, 0.26),
    ('Grower 25-50 kg', 3300, 0.98, 1.12, 0.32, 0.65, 0.72, 0.19, 0.66, 0.31, 0.10, 0.08, 0.23),
    ('Grower 50-75 kg', 3300, 0.85, 0.97, 0.28, 0.57, 0.64, 0.17, 0.59, 0.27, 0.10, 0.08, 0.19),
    ('Finisher 75-100 kg', 3300, 0.73, 0.84, 0.25, 0.50, 0.56, 0.15, 0.52, 0.24, 0.10, 0.08, 0.17),
    ('Finisher 100-135 kg', 3300, 0.61, 0.71, 0.21, 0.43, 0.49, 0.13, 0.46, 0.21, 0.10, 0.08, 0.17),
]
PIG_SOW = [  # name, total Lys, Ca, STTD P, Na, Cl
    ('Sow gestation, parity 1, day 0-90', 0.61, 0.61, 0.27, 0.15, 0.12),
    ('Sow gestation, parity 1, day 90-115', 0.80, 0.83, 0.36, 0.15, 0.12),
    ('Sow gestation, parity 2+, day 0-90', 0.45, 0.49, 0.21, 0.15, 0.12),
    ('Sow gestation, parity 2+, day 90-115', 0.62, 0.72, 0.31, 0.15, 0.12),
    ('Sow lactation, 175 kg sow', 0.93, 0.71, 0.36, 0.20, 0.16),
    ('Sow lactation, 210 kg sow', 0.90, 0.68, 0.34, 0.20, 0.16),
]


def _pigs():
    out = []
    for stage, me, sid, lys_t, met_t, mc_t, thr_t, trp_t, ca, sttd, na, cl, k in PIG_GROW:
        lines = [L('ME_KCAL', 'asfed', 1, me), L('SID_LYS', 'ME_KCAL', 10000, lys_me(sid, me))]
        lines += [L('SID_MET', 'SID_LYS', 100, round(100 * met_t / lys_t, 1)), L('SID_MC', 'SID_LYS', 100, round(100 * mc_t / lys_t, 1)),
                  L('SID_THR', 'SID_LYS', 100, round(100 * thr_t / lys_t, 1)), L('SID_TRP', 'SID_LYS', 100, round(100 * trp_t / lys_t, 1))]
        lines += [L('LYS_TOT', 'asfed'), L('CA', 'dm', 1, dm(ca)), L('AVP', 'dm', 1, dm(sttd)), L('TP', 'dm'), L('CA', 'AVP', 1),
                  L('NA', 'asfed', 1, na), L('CL', 'asfed', 1, cl), L('K', 'asfed', 1, k), L('CP', 'asfed')]
        out.append(dict(name=f'Pig - {stage}', species='pig', stage=stage, source=PIG_SRC[:300],
                        notes=(f'SID Lys {sid}% at {me} kcal/kg = {lys_me(sid, me)} g/Mcal (SID/total = {sid / lys_t:.2f} vs the verified total Lys '
                               f'{lys_t}%; confirm SID in your NRC copy). Other AAs = ratios from the NRC TOTAL columns (approximate).')[:300],
                        lines=lines))
    for stage, lys_t, ca, sttd, na, cl in PIG_SOW:
        lines = [L('ME_KCAL', 'asfed'), L('LYS_TOT', 'asfed', 1, lys_t), L('CA', 'dm', 1, dm(ca)), L('AVP', 'dm', 1, dm(sttd)), L('TP', 'dm'),
                 L('CA', 'AVP', 1), L('NA', 'asfed', 1, na), L('CL', 'asfed', 1, cl), L('K', 'asfed', 1, 0.20), L('CP', 'asfed')]
        out.append(dict(name=f'Pig - {stage}', species='pig', stage=stage, source=PIG_SRC[:300],
                        notes=('Sow lysine is TOTAL lysine (the table I could read gives total only). Enter SID Lys from your NRC copy to switch. '
                               'NRC assumes 3300 kcal/kg ME; energy left as an indicator.')[:300], lines=lines))
    return out


# --------------------------------------------------------------------------- Dairy (ration level, DM basis)
DAIRY_SRC = 'NASEM 2021 dairy guidelines via Merck Vet Manual "Feeding Guidelines for Large-Breed Dairy Cattle" (total ration, DM basis).'
DAIRY = [  # name, CP %DM, RUP %DM, NEL Mcal/kg DM (None = not given)
    ('Dry cow, far-off', 12.0, 1.9, 1.28), ('Dry cow, close-up', 14.3, 4.3, 1.49), ('Fresh cow', 17.5, 7.5, 1.70),
    ('Early lactation', 17.4, 7.4, 1.80), ('Mid lactation', 15.2, 5.2, 1.65), ('Late lactation', 14.1, 4.1, 1.36),
    ('Heifer 6 months', 15.0, 5.0, None), ('Heifer 12 months', 12.6, 2.6, None), ('Heifer 18 months', 12.0, 2.0, None),
    ('Heifer 24 months (close-up)', 15.0, 5.0, None),
]


def _dairy():
    out = []
    for stage, cp, rup, nel in DAIRY:
        lines = [L('CP', 'dm', 1, cp), L('RDP', 'dm', 1, 10.0), L('RUP', 'dm', 1, rup), L('NEL', 'dm', 1, nel), L('NDF', 'dm'), L('CA', 'dm'),
                 L('AVP', 'dm'), L('TP', 'dm'), L('CA', 'AVP', 1)]
        out.append(dict(name=f'Dairy TMR - {stage}', species='ruminant', stage=stage, source=DAIRY_SRC[:300],
                        notes=('TOTAL-RATION targets (forage + concentrate), NOT a dairy-meal spec: use the "Dairy concentrate" profile to formulate '
                               'your meal. CP, RDP, RUP per kg DM. NDF/Ca/P not given by the source: enter yours.')[:300], lines=lines))
    return out


def all_profiles():
    return _cobb() + _hyline() + _pigs() + _dairy()


def load_standard_profiles(db, RequirementProfile, RequirementLine):
    """Create any standard profile that does not exist yet. Never overwrites or deletes anything."""
    created, skipped = [], []
    existing = {p.name.lower() for p in RequirementProfile.query.all()}
    for spec in all_profiles():
        if spec['name'].lower() in existing:
            skipped.append(spec['name']); continue
        p = RequirementProfile(name=spec['name'][:100], species=spec['species'], stage=spec['stage'][:60],
                               source=spec['source'][:300], notes=spec['notes'][:300])
        p.lines = [RequirementLine(nutrient_code=c, per=per, scale=sc, min_value=mn, max_value=mx, tolerance=0.0,
                                   required=True, enabled=True, sort=i) for i, (c, per, sc, mn, mx) in enumerate(spec['lines'])]
        db.session.add(p); created.append(spec['name'])
    db.session.commit()
    return created, skipped
