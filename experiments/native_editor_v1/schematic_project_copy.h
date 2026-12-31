// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#define COPPERPATH_PROJECT_COPY_FILES_ONLY
#include "copperpath_pcb_project_copy.h"
#undef COPPERPATH_PROJECT_COPY_FILES_ONLY
#include "copperpath_review_gate.h"
#include <nlohmann/json.hpp>
#ifndef COPPERPATH_SCHEMATIC_COPY_FILES_ONLY
#include "copperpath_schematic_transaction.h"
#include <wx/dirdlg.h>
#endif

namespace COPPERPATH_NATIVE::SCHEMATIC_PROJECT_COPY
{
namespace fs = std::filesystem;
using PROJECT_COPY::FD;
using PROJECT_COPY::FILES;
using json = nlohmann::json;

inline void Require( bool ok, const char* message )
{
    if( !ok )
        throw std::runtime_error( message );
}

#ifndef COPPERPATH_SCHEMATIC_COPY_FILES_ONLY
inline fs::path ExternalSheet( const fs::path& working )
{
    wxString value;
    if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_SCHEMATIC_ORIGINAL" ), &value ) )
        return {};
    fs::path source( value.ToStdString( wxConvUTF8 ) );
    std::error_code error;
    Require( source.is_absolute() && source.filename() == working.filename() && source != working
             && fs::canonical( source, error ) == source && !error,
             "The original schematic moved or can no longer be identified. Reopen it to continue." );
    return source;
}
#endif

// Read-only electrical inspection can bind a larger companion without
// admitting that PCB to a project edit, handoff or export.
inline std::string ReadCompanion( int directory, const std::string& name )
{
    Require( fs::path( name ).extension() == ".kicad_pcb" && fs::path( name ).filename() == name,
             "Choose the paired PCB in this project." );
    auto bytes = PROJECT_COPY::Read( directory, name, NET_READING_BYTES );
    Require( bytes.size() > PROJECT_COPY::LIMIT, "The companion PCB changed. Reopen the project." );
    return bytes;
}

inline FILES PinnedFiles( int directory, const json& pins, const std::string& inspectionBoard = {} )
{
    FILES files;
    Require( pins.is_object() && pins.size() >= 2 && pins.size() <= 4, "The saved project file list is incomplete." );
    for( const auto& [name, hash] : pins.items() )
    {
        Require( fs::path( name ).filename() == name && name != "." && name != "..",
                 "A source member is outside the protected project." );
        const bool companion = !inspectionBoard.empty() && name == inspectionBoard;
        auto bytes = companion ? ReadCompanion( directory, name ) : PROJECT_COPY::Read( directory, name );
        const auto digest = Sha256Hex( bytes, companion );
        Require( digest.size() == 64 && hash == digest, "The original schematic, project settings or a companion changed. Reopen the current project." );
        files.emplace( name, std::move( bytes ) );
    }
    return files;
}

// A supervised pad comparison opens the sheet while PCB Editor retains
// both original locks. Verify those exact files, never a wildcard lock.
inline void CheckParentLock( int fd, const std::string& name, const json& pin )
{
    struct stat s{}, after{};
    const char* stale = "The PCB session changed. Compare the pad again in PCB Editor.";
    Require( fstatat( fd, name.c_str(), &s, AT_SYMLINK_NOFOLLOW ) == 0
             && S_ISREG( s.st_mode ) && s.st_uid == getuid() && s.st_nlink == 1, stale );
    const auto stamp = json::array( { s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size,
            s.st_mtimespec.tv_sec, s.st_mtimespec.tv_nsec, s.st_ctimespec.tv_sec, s.st_ctimespec.tv_nsec } );
    const auto& digest = pin.at( "sha256" );
    Require( stamp == pin.at( "stat" ) && digest.is_string()
             && Sha256Hex( PROJECT_COPY::Read( fd, name, 1024 ) ) == digest.get_ref<const std::string&>()
             && fstatat( fd, name.c_str(), &after, AT_SYMLINK_NOFOLLOW ) == 0
             && PROJECT_COPY::SameEntry( s, after ), stale );
}

// Only copy files belonging to this design. Keep a directly accompanying
// licence/notice verbatim; another board, local library or opaque sidecar
// needs its own dependency check, even when the private importer omitted it.
inline FILES OriginalNotices( const fs::path& original, const json& pins, bool* inspectionOnly = nullptr,
                              bool largeCompanion = false, const json& parentLocks = nullptr )
{
    Require( !largeCompanion || !original.empty(), "Reopen the paired project to verify the original board." );
    if( original.empty() )
        return {};
    const auto name = original.filename().string(), stem = original.stem().string();
    const std::set<std::string> design{ name, stem + ".kicad_pro", stem + ".kicad_pcb", stem + ".kicad_prl" };
    std::error_code error;
    Require( original.is_absolute() && original.extension() == ".kicad_sch" && fs::canonical( original, error ) == original
             && !error && pins.contains( name ) && pins.contains( stem + ".kicad_pro" ),
             "The original sheet or its matching project file is missing." );
    for( const auto& entry : pins.items() )
        Require( design.count( entry.key() ), "The original project file list includes a different design." );
    FD directory( open( original.parent_path().c_str(), O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
    Require( directory.fd >= 0, "The original project folder cannot be opened to check its dependencies." );
    Require( !largeCompanion || ( inspectionOnly && *inspectionOnly && pins.contains( stem + ".kicad_pcb" ) ),
             "The larger board supports electrical inspection only." );
    PinnedFiles( directory.fd, pins, largeCompanion ? stem + ".kicad_pcb" : std::string{} );
    const auto members = PROJECT_COPY::Names( directory.fd );
    static const std::set<std::string> notices{
        "LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "LICENCE.md", "LICENCE.txt",
        "COPYING", "COPYING.md", "COPYING.txt", "NOTICE", "NOTICE.md", "NOTICE.txt" };
    static const std::set<std::string> readmes{ "README", "README.md", "README.txt", "README.rst" };
    if( !parentLocks.is_null() )
    {
        Require( inspectionOnly && *inspectionOnly && !largeCompanion && pins.contains( stem + ".kicad_pcb" )
                 && parentLocks.is_object() && parentLocks.size() == 2,
                 "Only a checked pad can open a paired read-only inspection." );
        for( const auto& ext : { ".kicad_pcb.lck", ".kicad_pro.lck" } )
        {
            const auto key = "~" + stem + ext;
            Require( members.count( key ) && parentLocks.contains( key ),
                     "Return to PCB Editor and compare the pad again." );
            CheckParentLock( directory.fd, key, parentLocks.at( key ) );
        }
    }
    FILES result;
    for( const auto& name : members )
    {
        if( pins.contains( name ) || parentLocks.contains( name ) )
            continue;
        // An adjacent document supplies neither connectivity nor engineering authority. Its
        // contents stay private. Publishing still requires the original strict dependency check.
        if( inspectionOnly && readmes.count( name ) )
        {
            struct stat file{};
            Require( fstatat( directory.fd, name.c_str(), &file, AT_SYMLINK_NOFOLLOW ) == 0
                     && S_ISREG( file.st_mode ) && file.st_nlink == 1,
                     "This source has an ambiguous README entry. Inspect its connections directly in KiCad." );
            *inspectionOnly = true;
            continue;
        }
        if( name == ".DS_Store" )
        {
            struct stat metadata{};
            Require( fstatat( directory.fd, name.c_str(), &metadata, AT_SYMLINK_NOFOLLOW ) == 0
                     && S_ISREG( metadata.st_mode ), "The source Finder metadata is not a regular file." );
            continue;
        }
        if( !notices.count( name ) )
            throw std::runtime_error( "The original project has an additional file or open-editor lock (" + name
                                  + "). This checked copy supports one flat project and its license notices." );
        Require( result.size() < 4, "The source has more license and notice files than this checked export can preserve." );
        result.emplace( name, PROJECT_COPY::Read( directory.fd, name, 64 * 1024 ) );
    }
    struct stat opened{}, named{};
    Require( !fstat( directory.fd, &opened ) && !lstat( original.parent_path().c_str(), &named )
             && S_ISDIR( named.st_mode ) && opened.st_dev == named.st_dev && opened.st_ino == named.st_ino
             && members == PROJECT_COPY::Names( directory.fd ), "The original project folder changed while it was checked." );
    return result;
}

inline std::string NoticeIdentity( const FILES& files )
{
    json hashes = json::object();
    for( const auto& [name, bytes] : files )
        hashes[name] = Sha256Hex( bytes );
    return hashes.dump();
}

inline json CheckSheetProfile( const std::string& profile, const std::string& saved,
                               const fs::path& sheet, const std::string& id, const std::string& nilId )
{
    const std::string stem = sheet.stem().string(), project = stem + ".kicad_pro";
    auto expected = json::parse( profile );
    // A normalized last-key-wins object cannot authenticate ambiguous settings.
    const char* ambiguous = "The project settings are ambiguous. Check the saved project in KiCad.";
    Require( saved.find( '\0' ) == saved.npos, ambiguous );
    std::vector<std::set<std::string>> keys;
    auto actual = json::parse( saved, [&]( int depth, json::parse_event_t event, json& item ){
        Require( depth <= 64, ambiguous );
        if( event == json::parse_event_t::object_start )
            keys.emplace_back();
        else if( event == json::parse_event_t::key )
            Require( !keys.empty() && keys.back().insert( item.get<std::string>() ).second, ambiguous );
        else if( event == json::parse_event_t::object_end )
            keys.pop_back();
        return true;
    } );
    // KiCad 10.0.8 also serializes its implicit defaults on native save.
    // Pin all 47 severities, the integer pin map, empty exclusions and schema.
    // Only the comparison copy changes. Publication uses the original bytes.
    if( actual.contains( "erc" ) && !expected.contains( "erc" ) )
    {
        Require( Sha256Hex( actual.at( "erc" ).dump() )
                     == "0f8de19faa92c07210facc99d1a67570dca7b4f75e6dda0a48d3127e1cecee7a",
                 "This project uses different electrical rules. Keep those settings and review the change in KiCad. "
                 "Copperpath can export only the verified KiCad 10.0.8 default ERC profile." );
        expected["erc"] = actual.at( "erc" );
    }
    expected["meta"]["filename"] = project;
    const auto& sheets = actual.at( "schematic" ).at( "top_level_sheets" );
    Require( sheets.is_array() && sheets.size() == 1 && sheets.at(0).at("filename") == sheet.filename().string()
             && ( sheets.at(0).at("uuid") == id || sheets.at(0).at("uuid") == nilId )
             && sheets.at(0).at("name") == stem && sheets.at(0).size() == 3,
             "The saved project must name this single root sheet. Check the project and schematic names." );
    expected["schematic"]["top_level_sheets"] = sheets;
    if( actual.contains( "sheets" ) && actual.at("sheets") == json::array({json::array({id, stem})}) )
        expected["sheets"] = actual.at("sheets");
    // A fresh sheet may specify KiCad's 6 mil wire width explicitly.
    // Match both profiles without rewriting the project or permitting other overrides.
    if( actual.contains( "net_settings" ) && actual.at( "net_settings" ) != expected.at( "net_settings" ) )
    {
        auto& classes = expected.at( "net_settings" ).at( "classes" );
        const auto& savedClasses = actual.at( "net_settings" ).at( "classes" );
        Require( classes.size() == 1 && classes.at(0).at("name") == "Default"
                 && !classes.at(0).contains("wire_width") && savedClasses.size() == 1
                 && savedClasses.at(0).contains("wire_width") && savedClasses.at(0).at("wire_width").is_number_integer()
                 && savedClasses.at(0).at("wire_width") == 6,
                 "The net classes differ from the supported new-sheet settings." );
        classes.at(0)["wire_width"] = 6;
    }
    for( const auto& [section, content] : actual.items() )
        Require( expected.contains( section ) && expected.at( section ) == content,
                 "Checked schematic export supports the stock flat-project settings profile. This project has additional settings or a dependency that has not been verified." );
    return actual;
}

inline void CheckLayoutModels( const fs::path& stock, const PASSIVE_CHANGE& change )
{
    const char* changed = "The reviewed stock 3D models changed. Recheck the value before saving this copy.";
    Require( stock.is_absolute() && fs::canonical( stock ) == stock
             && ( change.PairedPower() || change.PairedSupply() || ( change.rangeQuestion.empty()
                    && change.stockModels.size() >= 2 && change.stockModels.size() <= 3 ) ), changed );
    for( const auto& [name, pin] : change.stockModels )
    {
        Require( name.starts_with( "3dmodels/" ) && name.ends_with( ".step" ), changed );
        const auto suffix = PROJECT_COPY::StockModelSuffix( "${KICAD10_3DMODEL_DIR}/" + name.substr( 9 ) );
        const auto file = stock / suffix;
        Require( suffix.string() == name.substr( 9 ) && fs::canonical( file ) == file, changed );
        FD dir( open( file.parent_path().c_str(), O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
        Require( dir.fd >= 0 && DigestMatches( PROJECT_COPY::Read( dir.fd, file.filename().string() ), pin )
                 && fs::canonical( file ) == file, changed );
    }
}

#ifndef COPPERPATH_SCHEMATIC_COPY_FILES_ONLY
inline json CheckedExportSettings( const SCHEMATIC_TRANSACTION_DETAIL::ROOT& root,
                                   const fs::path& sheet, const std::string& saved )
{
    wxString block;
    Require( wxGetEnv( wxS("COPPERPATH_NATIVE_INDICATOR_BLOCK"), &block ), "The installed design resources are unavailable." );
    const fs::path blockPath( block.ToStdString(wxConvUTF8) );
    const auto example = blockPath.parent_path().parent_path().parent_path().parent_path() / "owned-placement-routing" / "source";
    FD directory( open( example.c_str(), O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
    auto profile = PROJECT_COPY::Read( directory.fd, "owned-placement-ordinary.kicad_pro" );
    Require( Sha256Hex( profile ) == "12b6713ee09ebd4345efa3fc2841c4879af6c3085b1a7c0cd3153aefdb0e9989",
             "The installed project settings profile could not be verified." );
    return CheckSheetProfile( profile, saved, sheet, root.sheet->m_Uuid.AsStdString(), niluuid.AsStdString() );
}

inline void CheckDependencies( const SCHEMATIC_TRANSACTION_DETAIL::ROOT& root,
                               const fs::path& sheet, const FILES& files,
                               const PASSIVE_CHANGE* value = nullptr )
{
    const std::string stem = sheet.stem().string(), pcb = stem + ".kicad_pcb", project = stem + ".kicad_pro";
    const bool layout = value && !value->pairedBoardHash.empty();
    if( value )
        Require( layout == bool( files.count( pcb ) )
                 && ( value->PairedPower() || value->PairedSupply() || layout == value->rangeQuestion.empty() ),
                 "The saved PCB no longer matches this value review." );
    if( layout )
    {
        wxString models;
        Require( DigestMatches( files.at( pcb ), value->pairedBoardHash )
                 && wxGetEnv( wxS( "KICAD10_3DMODEL_DIR" ), &models ),
                 "The saved layout or installed model directory changed. Check the value again." );
        CheckLayoutModels( fs::path( models.ToStdString( wxConvUTF8 ) ), *value );
    }
    if( files.count( pcb ) && !layout )
    {
        // This PCB's original embedded footprint geometry and absence of
        // linked artwork, models or custom rule files have been audited.
        Require( Sha256Hex( files.at( pcb ) ) == "3b70e68cd1ebdc81e5e747efad5a2b2f95c5946aa150f1c98922fc2abb325068"
                 && Sha256Hex( files.at( sheet.filename().string() ) ) == "79ed76c28d7969535966d52c89d22ab9786a2be5f97418b9f7aefda6a1e64c9c"
                 && Sha256Hex( files.at( project ) ) == "12b6713ee09ebd4345efa3fc2841c4879af6c3085b1a7c0cd3153aefdb0e9989",
                 "This project's PCB companions and external dependencies have not been verified. Checked export supports the bundled PCB example or a supported schematic-only project." );
    }
    else
    {
        // Compare the settings which KiCad would take to a different folder,
        // including file paths, against the installed dependency-free profile.
        // Absent top-level sections use KiCad defaults. Existing sections
        // keep their exact bytes. The design filename/root are project-specific.
        CheckedExportSettings( root, sheet, files.at( project ) );
    }

    // Source/candidate checks already prove every embedded symbol is used
    // and every newly used stock definition equals the reviewed block.
    // Check external symbol/footprint/simulation associations as well.
    const std::map<wxString, wxString> stock{
        { wxS("Connector_Generic:Conn_01x02"), wxS("Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical") },
        { wxS("Device:R"), wxS("Resistor_SMD:R_0603_1608Metric") },
        { wxS("Device:LED"), wxS("LED_SMD:LED_0603_1608Metric") } };
    // Limited to the paired supply and tolerance reviews. These dependencies
    // are pinned by the worker and rechecked before the native transaction.
    const bool supply = value && SupplyBandQuestion( value->rangeQuestion );
    const bool pairedPower = value && value->PairedPower();
    std::set<std::string> expectedModels;
    if( ( supply || pairedPower ) && layout )
    {
        FD dir( open( sheet.parent_path().c_str(), O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
        Require( dir.fd >= 0 && !PROJECT_COPY::Names( dir.fd ).count( "~" + pcb + ".lck" ),
                 "Close the PCB editor and recheck this value before continuing." );
    }
    const std::map<wxString, wxString> regulator{
        { wxS("Regulator_Switching:TLV62569DBV"), wxS("Package_TO_SOT_SMD:SOT-23-5") },
        { wxS("Device:L"), wxS("Inductor_SMD:L_0805_2012Metric") },
        { wxS("Device:C"), wxS("Capacitor_SMD:C_0805_2012Metric") },
        { wxS("power:PWR_FLAG"), wxEmptyString } };
    for( SCH_ITEM* item : root.screen->Items() )
    {
        auto* symbol = dynamic_cast<SCH_SYMBOL*>( item );
        if( !symbol ) continue;
        const auto lib = symbol->GetLibId().Format().wx_str();
        const auto* footprint = symbol->GetField( FIELD_T::FOOTPRINT );
        const auto found = stock.find( lib );
        const bool stockPart = found != stock.end() && footprint
                               && ( footprint->GetText().empty() || footprint->GetText() == found->second );
        const bool ownedPart = files.count( pcb ) && !layout && footprint
                        && ( ( lib == wxS("OwnedPlacement:Dual") && footprint->GetText() == wxS("owned_placement_dual") )
                             || ( lib == wxS("OwnedTransport:Terminal") && footprint->GetText() == wxS("owned1007_transport_terminal") ) );
        // The range worker has verified the embedded definitions and the
        // assigned stock packages against the installed libraries.
        const bool rangedCap = value && footprint
                && lib == wxS("Device:C") && footprint->GetText() == wxS("Capacitor_SMD:C_0603_1608Metric");
        if( supply || pairedPower )
        {
            if( pairedPower )
                Require( stockPart && lib != wxS("Device:LED") && !footprint->GetText().empty(),
                         "Check the linked resistor and header packages before saving." );
            else
                Require( footprint && ( ( regulator.contains( lib ) && regulator.at( lib ) == footprint->GetText() )
                                    || ( stockPart && !footprint->GetText().empty()
                                         && ( !layout || lib != wxS("Device:LED") ) ) || rangedCap ),
                     "This regulator review needs the verified stock symbols and packages. No copy was made." );
            if( layout && !footprint->GetText().empty() )
            {
                const auto package = footprint->GetText().ToStdString( wxConvUTF8 );
                const auto split = package.find( ':' );
                expectedModels.insert( "3dmodels/" + package.substr( 0, split ) + ".3dshapes/"
                                       + package.substr( split + 1 ) + ".step" );
            }
        }
        else
            Require( ( stockPart && ( !layout || ( !footprint->GetText().empty() && lib != wxS("Device:LED") ) ) )
                     || ownedPart || rangedCap,
                     "This symbol or footprint has an unverified library dependency. Keep the original libraries with this project." );
        for( const auto& field : symbol->GetFields() )
        {
            const auto name = field.GetName( false );
            Require( ( name != wxS("Sim.Library") && name != wxS("Spice_Lib_File") ) || field.GetText().empty(),
                     "A symbol uses an external simulation library. Its transfer has not been verified." );
        }
    }
    if( ( supply || pairedPower ) && layout )
        Require( expectedModels.size() == value->stockModels.size()
                 && std::all_of( expectedModels.begin(), expectedModels.end(),
                                 [&]( const auto& name ){ return value->stockModels.contains( name ); } ),
                 "The board packages no longer match the reviewed models. Compare the sheet again." );
}
#endif
}
