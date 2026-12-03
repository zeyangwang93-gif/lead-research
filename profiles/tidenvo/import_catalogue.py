"""Extract the reviewed 2026 edition with Poppler pdftotext -raw. Page numbers are 1-based."""
import argparse
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

EDITION_HASH = "c365a419dd9d9c34ef8a0f3eb7b094f3370d81d6df2bc87b82b0ee3ff0a0d920"


def extract(pdf, pdftotext):
    checksum = hashlib.sha256(pdf.read_bytes()).hexdigest()
    if checksum != EDITION_HASH:
        raise ValueError("Different PDF edition: review column and configuration mappings before importing")
    raw = subprocess.check_output([pdftotext, "-raw", "-enc", "UTF-8", str(pdf), "-"]).decode("utf8")
    pages = raw.strip().split("\f")
    if len(pages) != 24:
        raise ValueError("Expected 24 pages")

    def ref(page, quote):
        if quote not in " ".join(pages[page-1].split()):
            raise ValueError(f"Page {page} does not contain {quote!r}")
        return dict(page=page, original=quote, method="pdf_text")

    def line(page, prefix):
        lines = pages[page-1].splitlines()
        if page in (16,17,18):
            lines = lines[next(i for i,s in enumerate(lines) if s.endswith(" SPECIFICATION"))+1:]
        if page == 12 and prefix == "Battery":
            lines = lines[lines.index("PRODUCT & ELECTRICAL SPECIFICATION")+1:]
        matches = [s.strip() for s in lines if s.startswith(prefix + " ")]
        if len(matches) != 1:
            raise ValueError(f"Ambiguous or missing row {prefix!r} on p.{page}")
        return matches[0]

    models = {}

    def create(model, series, keywords):
        family = series.split()[0]
        models[model.lower()] = dict(model=model, series=series, keywords=keywords, parameters={},
                                     evidence=[ref(2,model),ref(1 if family!="TD-PC501" else 2,family)])

    def fact(model, key, value, *evidence):
        params = models[model.lower()]["parameters"]
        if key in params:
            raise ValueError(f"Duplicate field: {model}/{key}")
        params[key] = dict(fact_id=f"tidenvo/{model}/{key}", value=value, evidence=list(evidence))

    def table(model, page, labels, extras=None):
        for label, key in labels.items():
            row = line(page, label)
            fact(model, key, row[len(label)+1:], ref(page,row), *(extras or {}).get(key, []))

    def guide(model, page):
        rows = pages[page-1].split("1 Product ratings")[0].splitlines()
        row, = [s for s in rows if s.startswith(model+" ")]
        return ref(page,row)

    def text_fact(model, key, page, quote):
        fact(model,key,quote,ref(page,quote))

    def split_pair(model, combined_key, first, second):
        params = models[model.lower()]["parameters"]
        combined = params.pop(combined_key)
        left,right = combined["value"].split(" / ")
        fact(model,first,left,*combined["evidence"])
        fact(model,second,right,*combined["evidence"])

    for i in range(101,107):
        m = f"TD-PC{i}"
        cordless = i <= 103
        surface = i in (103,105,106)
        connected = i in (102,106)
        page = [6,6,7,8,9,9][i-101]
        create(m,"TD-PC100 Series",["cordless" if cordless else "AC/DC",
                                     "cleaning buoy" if surface else "waterline",
                                     "signal buoy" if connected else "remote control"])
        row = guide(m,3)
        model_ref = ref(page,m)
        fact(m,"product_type","Cordless pool cleaner" if cordless else "Externally powered pool cleaner",row,model_ref)
        fact(m,"power_source","Battery" if cordless else "External AC/DC supply and cable",row,model_ref)
        duration = "battery_runtime" if cordless else "ac_dc_runtime"
        operation = "Battery operation" if cordless else "AC/DC operation"
        fact(m,duration,"2–3.5 h nominal" if cordless else "8 h rated with external AC/DC",ref(12,line(12,operation)),row,model_ref)
        area = "Cordless coverage" if cordless else "Wired coverage"
        fact(m,"pool_area",line(12,area)[len(area)+1:]+" (nominal)",ref(12,line(12,area)),row,model_ref)
        detail = {6:"100 m² nominal coverage / 2-3.5 h runtime",7:"100 m² Nominal pool area 2-3.5 h Battery runtime",
                  8:"Up to 800 m² Wired coverage 8 h Rated operation with AC/DC",
                  9:"Up to 800 m² wired coverage / 8 h rated AC/DC operation"}[page]
        for field in ("pool_area",duration):
            models[m.lower()]["parameters"][field]["evidence"][-1]=ref(page,detail)
        fact(m,"surface_collection","Included with cleaning buoy" if surface else "Not included in this configuration",row,ref(3,"Surface cleaning uses the TD-PC100 cleaning buoy."))
        fact(m,"cleaning_coverage","Floor, walls and waterline" + ("; surface via cleaning buoy" if surface else ""),row,ref(5,"Four cleaning zones, with surface collection on equipped configurations."),model_ref)
        table(m,11,{"Robot motors":"robot_motors","Rated pump flow":"pump_flow","Filter capacity":"filter_capacity",
                    "Standard filtration":"standard_filtration","Optional filtration":"optional_filtration",
                    "Roller brush width":"brush_width","Suction ports":"suction_ports","Wheel system":"wheel_system",
                    "Travel speed":"travel_speed","Sensors":"sensors","Positioning":"positioning","Cleaning paths":"paths",
                    "Cleaning modes":"cleaning_modes","Remote control":"remote_control","Waterline parking":"waterline_parking",
                    "Low battery stop":"low_battery_stop"},
              {"pump_flow":[ref(5,"5460 GPH Rated pump flow")],"filter_capacity":[ref(5,"4 L Filter capacity")]})
        table(m,12,{"Pool installation":"installation","Pool surfaces":"pool_surfaces","Pool shapes":"pool_shapes",
                    "Water depth":"water_depth","Pool bottom":"pool_bottom","Other bottom forms":"other_bottom_forms",
                    "Robot dimensions":"dimensions","Package dimensions":"package_dimensions","Robot weight":"weight",
                    "Waterproof rating":"waterproof_rating","Status indicator":"status_indicator"})
        fact(m,"working_power","190 W with cleaning buoy" if surface else "140 W",ref(12,line(12,"Power")),row)
        if surface:
            fact(m,"motors_with_buoy","5 + 1 motors",ref(11,line(11,"With cleaning buoy")),row)
        if cordless:
            table(m,12,{"Charging time":"charging_time","Battery":"battery_capacity","Charger input":"charger_input","Charger output":"charger_output"},
                  {"battery_capacity":[ref(page,"9000 mAh battery")]})
        else:
            text_fact(m,"cable_options",10,"Cable options: 15, 30, 40 or 50 metres.")
        if connected:
            config_ref = ref(page,"Adds a signal buoy" if i==102 else "Adds a signal buoy to the TD-PC105 configuration.")
            for label,key,value in [("App connection","app_connection","Bluetooth / Wi-Fi with signal buoy"),
                                    ("OTA updates","ota","Supported with signal buoy"),
                                    ("Scheduled cleaning","scheduled_cleaning","Connectivity configuration dependent; confirm selected package")]:
                fact(m,key,value,ref(11,line(11,label)),config_ref,ref(11,"App, OTA and scheduling availability depend on the selected connectivity configuration."))
        text_fact(m,"fault_alarm",11,"Fault alarm is supported.")

    m="TD-PC201"
    create(m,"TD-PC200",["long-runtime cordless","400 m²","curved-wall","sports-car"])
    summary=guide(m,3)
    fact(m,"product_type","Long-runtime cordless pool cleaner",ref(13,"LONG-RUNTIME CORDLESS"),summary)
    fact(m,"power_source","Battery",summary)
    table(m,15,{"Cleaning area":"nominal_pool_area","Battery capacity":"battery_capacity","Runtime":"rated_battery_runtime",
                "Charging time":"charging_time","Suitable water depth":"water_depth","Movement speed":"travel_speed",
                "Filtration accuracy":"filtration","Filter volume":"filter_capacity","Motor power":"motor_power",
                "Battery voltage":"battery_voltage","Adapter input":"adapter_input","Input frequency / current":"adapter_frequency_current",
                "Adapter output":"adapter_output","App control":"app_control","Remote control":"remote_control","OTA updates":"ota",
                "Package dimensions":"package_dimensions","Colour options":"colours"},
          {"nominal_pool_area":[ref(13,"400 m² Nominal cleaning area"),summary],"battery_capacity":[ref(13,"10400 mAh battery")],
           "rated_battery_runtime":[ref(13,"4 h Rated battery runtime"),summary],"filter_capacity":[ref(13,"3.5 L filter basket")],
           **{k:[ref(13,"App control / Remote control / OTA updates")] for k in ("app_control","remote_control","ota")}})
    text_fact(m,"navigation",14,"Intelligent path planning and multi-sensor positioning support route coverage.")
    text_fact(m,"wall_cleaning",14,"Wall detection, curved-wall climbing and front scrubbing brushes support pool-surface cleaning.")
    text_fact(m,"start_and_control",14,"One-button start, app control and remote operation.")
    text_fact(m,"low_battery_stop",14,"Automatic edge stop at low battery.")
    text_fact(m,"obstacle_avoidance",13,"Automatic obstacle avoidance")
    text_fact(m,"styling",13,"Sports-car styling.")
    text_fact(m,"supplied_items",23,"Pool cleaning robot 1 Power adapter 1 User manual 1 Remote control 1 Quick start guide 1 Charging cable 1")

    for m,p,series,keywords,kind in [
        ("TD-PC301",16,"TD-PC300",["compact","self-parking","lightweight"],"Compact cordless pool cleaner"),
        ("TD-PC302",17,"TD-PC300",["wall and waterline","optional app","ultrasonic detection"],"Wall and waterline pool cleaner"),
        ("TD-PS101",18,"TD-PS100",["solar","skimmer","floating debris","surface skimmer"],"Solar powered pool skimmer")]:
        create(m,series,keywords)
        summary=guide(m,4)
        fact(m,"product_type",kind,summary,ref(p,m))
        fact(m,"power_source","Solar / adaptor charging" if p==18 else "Battery",summary)
        fields={"Battery capacity":"battery_capacity","Charging time":"charging_time"}
        if p==16:
            fields.update({"Rated power":"rated_power","Rated voltage":"rated_voltage","Flow rate":"flow_rate","Working time":"battery_runtime","Cleaning modes":"cleaning_modes","Net weight":"weight"})
            text_fact(m,"features",p,"One-press activation and smart self-parking.")
        elif p==17:
            fields.update({"Rated power / voltage":"rated_power_voltage","Working time":"battery_runtime","Flow rate":"flow_rate",
                           "Brushless motors":"motors","Ultrasonic detection":"sensors","Cleaning modes":"cleaning_modes",
                           "Filter basket capacity":"filter_capacity","App control":"app_control","Net weight":"weight"})
            text_fact(m,"cleaning_coverage",p,"Wall and waterline cleaning")
        else:
            fields.update({"Rated power / voltage":"rated_power_voltage","Charging method":"charging_method","Motors":"motors",
                           "Obstacle avoidance":"sensors","Filter basket capacity":"filter_capacity","Filtration":"filtration","Control":"control"})
            text_fact(m,"application",p,"A dedicated robotic skimmer for floating debris.")
        table(m,p,fields,{"weight":[summary]} if p==16 else {})
        if p in (17,18):
            split_pair(m,"rated_power_voltage","rated_power","rated_voltage")
        if p in (16,17):
            models[m.lower()]["parameters"]["battery_runtime"]["evidence"].append(summary)

    # The raw PDF reading order follows rows. Layout mode shifts the last column
    # after its two-line cleaning mode. Require each complete reviewed row.
    matrix=[
        ("Applicable pool size","pool_area",["200 m²","200 m²","300 m²"]),
        ("Cordless / smart route","cordless_and_smart_route",["Yes / Yes"]*3),
        ("Auto-dock at low battery","low_battery_auto_dock",["Yes"]*3),
        ("Self-righting","self_righting",["No","Yes","Yes"]),
        ("Underwater remote control","underwater_remote",["No"]*3),
        ("Cleaning modes","cleaning_modes",["All-cover / Wall / Floor"]*2+["All-cover / Wall / Floor Waterline"]),
        ("Working time","battery_runtime",["1.5–2.5 h","2–3 h","2–3 h"]),
        ("Charging time / current","charging_time_current",["4 h / 2 A","4.5 h / 2.3 A","5 h / 2.2 A"]),
        ("Filtration","filtration",["300 μm","250 μm","250 μm"]),
        ("Battery voltage / capacity","battery_voltage_capacity",["18.5 V / 7800 mAh","22.2 V / 7800 mAh","22.2 V / 10400 mAh"]),
        ("Waterproof rating","waterproof_rating",["IPX8"]*3),
        ("Motors","motors",["2 brushless motors"]*3),
        ("Maximum working power","max_working_power",["120 W"]*3),
        ("Carton size (mm)","carton_dimensions_mm",["440 × 410 × 300","520 × 475 × 295","580 × 460 × 330"])]
    header=ref(20,"SPECIFICATION TD-PC401 TD-PC402 TD-PC403")
    for col,m in enumerate(("TD-PC401","TD-PC402","TD-PC403")):
        create(m,"TD-PC400 Series",["smart route","200 m²" if col<2 else "300 m²","self-righting" if col else "1.5–2.5 h"])
        summary=guide(m,4)
        fact(m,"product_type","Cordless pool cleaning robot",ref(19,"CORDLESS POOL CLEANING ROBOTS"),summary)
        fact(m,"power_source","Battery",summary)
        for label,key,values in matrix:
            row=ref(20," ".join([label,*values]))
            refs=[row,header]
            if key in ("pool_area","battery_runtime","cleaning_modes") or (key=="self_righting" and col):
                refs.append(summary)
                refs.append(ref(19,m+" "+["200 m²","200 m²","300 m²"][col]+" Applicable pool size "+["1.5–2.5 h","2–3 h","2–3 h"][col]+" runtime"))
            value=values[col]
            if key=="cleaning_modes" and col==2:
                value="All-cover / Wall / Floor / Waterline"
            fact(m,key,value,*refs)
        split_pair(m,"battery_voltage_capacity","battery_voltage","battery_capacity")
        split_pair(m,"charging_time_current","charging_time","charging_current")

    m="TD-PC501"
    create(m,"TD-PC501",["PoolSense","Dreame Z1","180 m²","dual brushes"])
    models[m.lower()]["brand_review"]="DREAME Z1 designation; brand ownership, distribution authorization and manufacturing relationship with TIDENVO are unverified."
    text_fact(m,"catalogue_designation",21,"DREAME Z1")
    text_fact(m,"product_type",21,"CORDLESS POOL CLEANER")
    table(m,22,{"Cleaning area":"max_pool_area","Cleaning coverage":"cleaning_coverage","Runtime":"max_battery_runtime",
                "Charging time":"charging_time","Suction flow":"max_suction_flow","Filtration":"filtration","Cleaning modes":"cleaning_modes",
                "Pool type & material":"pool_type_material","Dimensions":"dimensions","Net weight":"weight","Power type":"power_source",
                "Brushes / pump motors":"brushes_and_pumps","Horizontal waterline cleaning":"horizontal_waterline",
                "App control":"app_control","Magnetic charging":"magnetic_charging","Navigation":"navigation"},
          {"max_pool_area":[ref(21,"180 m² Maximum cleaning area"),guide(m,4)],"max_battery_runtime":[ref(21,"4 h Maximum runtime"),guide(m,4)],
           "max_suction_flow":[ref(22,"Maximum suction flow is measured at maximum power, based on in-house laboratory data.")],
           "navigation":[ref(21,"PoolSense™ technology recognises pool shape and supports optimised zoning and S-shaped routes.")]})
    text_fact(m,"parking",21,"Automatic poolside parking")
    text_fact(m,"supplied_items",22,"Robot pool cleaner / Charger / Retrieval hook User manual / Quick start guide")

    # The edition hash and original-page references bind these values to the private input.
    contacts_page = " ".join(pages[23].split())
    email, = set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", contacts_page))
    phone, = set(re.findall(r"\+\d{1,3}(?:[ -]?\d){7,14}(?!\d)", contacts_page))
    identity=[]
    for key,value in [("company","Tidenvo Robotics Co., Ltd."),("brand","TIDENVO ROBOTICS"),("business","Robotic pool cleaning solutions"),
                      ("published_email",email),("published_whatsapp",phone)]:
        basis=f"{pdf.name}, p.24; supplier-published catalogue statement"
        if key.startswith("published_"):
            basis+="; contact channel listed only, reachability unverified"
        identity.append(dict(field=key,value=value,status="confirmed",basis=basis,evidence=[ref(24,value)]))
    return dict(supplier_id="tidenvo",test_profile=False,facts=identity,catalogue=dict(
        filename=pdf.name,edition=ref(1,"2026 / EXPANDED EDITION")["original"],sha256=checksum,pages=len(pages),
        extracted_at=datetime.now(timezone.utc).isoformat(),category_id="pool-cleaning-robots",category="Pool Cleaning Robots",
        models=models,unknowns=["factory ownership","actual manufacturer","OEM","ODM","production processes","factory scale",
                               "MOQ","lead time","prices","certifications and validity","target export markets","after-sales and warranty"]))


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("pdf",type=Path)
    cli.add_argument("output",type=Path)
    cli.add_argument("--pdftotext",default="pdftotext")
    args=cli.parse_args()
    result=extract(args.pdf,args.pdftotext)
    with args.output.open("x",encoding="utf8") as stream:
        json.dump(result,stream,ensure_ascii=False,indent=2)
        stream.write("\n")
