// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_review_gate.h"
#define COPPERPATH_PROJECT_COPY_FILES_ONLY
#include "copperpath_pcb_project_copy.h"
#undef COPPERPATH_PROJECT_COPY_FILES_ONLY
#include <nlohmann/json.hpp>
#include <wx/process.h>
#include <wx/stdpaths.h>
#include <wx/utils.h>

namespace COPPERPATH_NATIVE::FABRICATION_VIEWER
{
using namespace PROJECT_COPY;

struct MEMBER
{
    std::string digest;
    struct stat saved{}, reviewed{};
};

struct PACKAGE
{
    fs::path destination, privateFiles;
    struct stat savedDirectory{}, privateDirectory{};
    std::map<std::string, MEMBER> members;
};

// Capture the actual staging inodes inside Publish's verifier, before its exclusive rename.
inline PACKAGE Pin( const fs::path& dest, int stage, const fs::path& reviewed, int privateDir,
                    const nlohmann::json& digests, const FILES& files )
{
    PACKAGE package{};
    package.destination = dest;
    package.privateFiles = reviewed;
    Require( fstat( stage, &package.savedDirectory ) == 0 && fstat( privateDir, &package.privateDirectory ) == 0,
             "Could not identify the reviewed fabrication folders." );
    for( const auto& [name, bytes] : files )
    {
        auto& member = package.members[name];
        member.digest = digests.at( name ).get<std::string>();
        for( const auto& [dir, info] : { std::pair{ stage, &member.saved }, std::pair{ privateDir, &member.reviewed } } )
            Require( fstatat( dir, name.c_str(), info, AT_SYMLINK_NOFOLLOW ) == 0 && S_ISREG( info->st_mode )
                     && info->st_nlink == 1 && info->st_size >= 0 && size_t( info->st_size ) == bytes.size(),
                     "A fabrication file changed during publication." );
    }
    return package;
}

inline std::string VerifyFolder( const PACKAGE& package, bool saved )
{
    const fs::path& path = saved ? package.destination : package.privateFiles;
    const auto& identity = saved ? package.savedDirectory : package.privateDirectory;
    const char* changed = saved ? "The saved fabrication folder was moved or replaced. Review and save a fresh package."
                                : "The private review folder changed. Review and save a fresh package.";
    std::error_code ec;
    Require( fs::canonical( path, ec ) == path && !ec, changed );
    FD dir( open( path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    struct stat opened{}, last{};
    // A directory's change time can advance when the checked staging directory is renamed.
    Require( dir.fd >= 0 && fstat( dir.fd, &opened ) == 0 && S_ISDIR( opened.st_mode )
             && opened.st_dev == identity.st_dev && opened.st_ino == identity.st_ino
             && opened.st_uid == getuid() && !( opened.st_mode & 077 ), changed );
    auto names = Names( dir.fd );
    Require( names.size() == package.members.size(), "The fabrication folder gained or lost a file. Review and save a fresh package." );
    std::string verification;
    for( const auto& [name, member] : package.members )
    {
        Require( names.count( name ), "A reviewed filename changed. Review and save a fresh package." );
        const auto& pin = saved ? member.saved : member.reviewed;
        struct stat entry{};
        if( fstatat( dir.fd, name.c_str(), &entry, AT_SYMLINK_NOFOLLOW ) != 0 || !SameEntry( pin, entry ) )
            throw std::runtime_error( "A fabrication file changed or was replaced: " + name + ". Review and save a fresh package." );
        auto bytes = Read( dir.fd, name );
        Require( bytes.size() == size_t( pin.st_size ) && DigestMatches( bytes, member.digest ),
                 "A fabrication file differs from its accepted size or SHA-256. Review and save a fresh package." );
        if( !saved && name == "Verification.json" )
            verification = std::move( bytes );
    }
    Require( fs::canonical( path, ec ) == path && !ec && lstat( path.c_str(), &last ) == 0 && SameEntry( opened, last ), changed );
    return verification;
}

inline std::vector<std::string> PlotNames( const PACKAGE& package, const std::string& verification )
{
    // Bound the complete supported stack (fabrication_readback._layers), including its two drill files.
    // Stock 10.0.8 caps OpenProjectFiles at GERBER_DRAWLAYERS_COUNT == PCB_LAYER_ID_COUNT.
    constexpr size_t maxGerbers = 32 + 7, stockCapacity = 128;
    static_assert( maxGerbers + 2 <= stockCapacity );
    auto outputs = nlohmann::json::parse( verification ).at( "outputs" );
    const auto& layers = outputs.at( "gerbers" );
    const auto& drills = outputs.at( "drills" );
    Require( layers.is_array() && layers.size() >= 3 && layers.size() <= maxGerbers
             && drills.is_object() && drills.size() == 2, "The reviewed layer and drill set exceeds this viewer handoff." );
    std::vector<std::string> plots;
    std::set<std::string> remaining;
    for( const auto& [name, member] : package.members )
        if( name.ends_with( ".gbr" ) || name.ends_with( ".drl" ) )
            remaining.insert( name );
    const auto add = [&]( const nlohmann::json& row, const std::string& suffix ){
        auto name = row.at( "file" ).get<std::string>();
        Require( fs::path( name ).filename() == name && name.ends_with( suffix ) && remaining.erase( name ) == 1,
                 "The verified plot list differs from the saved package. Review and save a fresh package." );
        plots.push_back( std::move( name ) );
    };
    for( const auto& layer : layers ) add( layer, ".gbr" );
    add( drills.at( "PTH" ), "-PTH.drl" );
    add( drills.at( "NPTH" ), "-NPTH.drl" );
    Require( remaining.empty(), "An additional plot or drill file is missing from the review inventory." );
    return plots;
}

#ifdef __APPLE__
inline void VerifyImage( const fs::path& path, size_t size, std::string_view expected )
{
    std::error_code ec;
    Require( fs::canonical( path, ec ) == path && !ec, "The bundled KiCad 10.0.8 GerbView is missing or redirected." );
    FD dir( open( path.parent_path().c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    const auto bytes = Read( dir.fd, path.filename().string(), size );
    Require( bytes.size() == size, "The bundled GerbView was replaced. Reopen a verified Copperpath installation." );
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256( bytes.data(), static_cast<CC_LONG>( bytes.size() ), hash );
    constexpr char hex[] = "0123456789abcdef";
    for( size_t i = 0; i < sizeof( hash ); ++i )
        Require( hex[hash[i] >> 4] == expected[2*i] && hex[hash[i] & 15] == expected[2*i+1],
                 "The bundled GerbView failed its KiCad 10.0.8 identity check. Reopen a verified installation." );
}

inline fs::path ViewerProfile( const fs::path& job )
{
    FD parent( open( job.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    struct stat info{};
    std::string name( "gerbview-XXXXXXXX" );
    Require( fs::canonical( job ) == job && parent.fd >= 0 && fstat( parent.fd, &info ) == 0
             && info.st_uid == getuid() && !( info.st_mode & 077 ) && mkdtempat_np( parent.fd, name.data() ),
             "Could not create a private GerbView session." );
    FD profile( openat( parent.fd, name.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    for( const char* child : { "config", "cache", "documents", "third-party", "tmp", "home" } )
        Require( mkdirat( profile.fd, child, 0700 ) == 0, "Could not prepare private GerbView settings." );
    FD config( openat( profile.fd, "config", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    Require( mkdirat( config.fd, "10.0", 0700 ) == 0, "Could not prepare private KiCad 10 settings." );
    FD version( openat( config.fd, "10.0", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    Write( version.fd, "kicad_common.json",
           R"({"meta":{"version":5},"api":{"enable_server":false},"system":{"enable_sentry_reporting":false},)"
           R"("do_not_show_again":{"data_collection_prompt":true,"update_check_prompt":true}})" );
    Write( version.fd, "kicad.json",
           R"({"system":{"check_for_kicad_updates":false},"pcm":{"check_for_updates":false}})" );
    // The stock startup wizard needs valid global tables. Viewing artwork uses no component libraries.
    Write( version.fd, "sym-lib-table", "(sym_lib_table (version 7))\n" );
    Write( version.fd, "fp-lib-table", "(fp_lib_table (version 7))\n" );
    Write( version.fd, "design-block-lib-table", "(design_block_lib_table (version 7))\n" );
    return job / name;
}
#endif

inline long Open( const PACKAGE& package, const fs::path& runtime, wxProcess* observer, size_t& count )
{
#ifdef __APPLE__
    // installed_entry launches this exact PCB editor with network denied and its app/source write-protected.
    // The directly executed child inherits that sandbox. Supply only the viewer's isolated environment.
    const auto contents = runtime.parent_path().parent_path();
    const fs::path self( wxStandardPaths::Get().GetExecutablePath().ToStdString( wxConvUTF8 ) );
    Require( runtime == contents / "Resources/Copperpath" && fs::canonical( runtime ) == runtime
             && self == contents / "Applications/pcbnew.app/Contents/MacOS/pcbnew" && fs::canonical( self ) == self,
             "Open the saved package from the installed Copperpath PCB editor." );
    const auto stock = contents / "Resources/Validation/KiCad.app/Contents";
    const auto program = stock / "Applications/gerbview.app/Contents/MacOS/gerbview";
    VerifyImage( program, 500144, "809fff5aa33c50f245beb37fb04a661a1bae61efd00630417e0ca0ceeab78658" );
    VerifyImage( stock / "PlugIns/_gerbview.kiface", 12842288,
                 "2747d4d23189b93f7248a2f9f76d86d04e6687b7bca6dd093c60b273cd1b1ae8" );
    auto names = PlotNames( package, VerifyFolder( package, false ) );
    VerifyFolder( package, true );
    auto profile = ViewerProfile( package.privateFiles.parent_path() );
    auto wxPath = []( const fs::path& path ){ return wxString::FromUTF8( path.string() ); };
    wxExecuteEnv env;
    env.cwd = wxPath( profile );
    env.env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin";
    env.env["HOME"] = env.env["CFFIXED_USER_HOME"] = wxPath( profile / "home" );
    env.env["TMPDIR"] = wxPath( profile / "tmp" );
    env.env["KICAD_CONFIG_HOME"] = wxPath( profile / "config" );
    env.env["KICAD_CACHE_HOME"] = env.env["XDG_CACHE_HOME"] = wxPath( profile / "cache" );
    env.env["KICAD_DOCUMENTS_HOME"] = wxPath( profile / "documents" );
    env.env["KICAD10_3RD_PARTY"] = wxPath( profile / "third-party" );
    env.env["FONTCONFIG_FILE"] = wxPath( contents / "Resources/fonts.conf" );
    for( const wxString& key : { wxS( "USER" ), wxS( "LANG" ), wxS( "LC_ALL" ) } )
    {
        wxString value;
        if( wxGetEnv( key, &value ) ) env.env[key] = value;
    }
    std::vector<std::wstring> args{ wxPath( program ).ToStdWstring() };
    for( const auto& name : names ) args.push_back( wxPath( package.privateFiles / name ).ToStdWstring() );
    std::vector<const wchar_t*> argv;
    for( const auto& arg : args ) argv.push_back( arg.c_str() );
    argv.push_back( nullptr );
    count = names.size();
    return wxExecute( argv.data(), wxEXEC_ASYNC, observer, &env );
#else
    throw std::runtime_error( "The bundled GerbView handoff requires the qualified macOS installation." );
#endif
}
}
