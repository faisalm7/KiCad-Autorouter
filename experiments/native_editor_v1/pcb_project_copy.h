// SPDX-License-Identifier: GPL-3.0-or-later
#ifndef COPPERPATH_PROJECT_FILES_INCLUDED
#define COPPERPATH_PROJECT_FILES_INCLUDED

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <type_traits>
#include <cstdlib>
#include <dirent.h>
#include <fcntl.h>
#include <filesystem>
#include <iterator>
#include <map>
#include <memory>
#include <set>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __APPLE__
#include <sys/stdio.h>
#endif

namespace COPPERPATH_NATIVE
{
inline std::string FoldPcbLibraryPath( std::string path )
{
    for( char& c : path )
        if( c >= 'A' && c <= 'Z' ) c = static_cast<char>( c + ('a' - 'A') );
    return path;
}

inline bool PcbLibraryName( const std::string& part )
{
    constexpr std::string_view first = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_";
    return !part.empty() && first.find( part.front() ) != first.npos && part.back() != ' ' && part.back() != '.'
           && std::all_of( part.begin(), part.end(), [=]( char c ){
                  return first.find( c ) != first.npos || std::string_view( ".+()[] -" ).find( c ) != first.npos;
              } );
}

// Match the portable project-relative member names accepted by project_footprints.py.
inline bool PcbFootprintMemberPath( const std::string& name )
{
    namespace fs = std::filesystem;
    const fs::path relative( name );
    const auto parent = relative.parent_path();
    const auto leaf = relative.filename();
    if( name.size() > 152 || relative.is_absolute() || name.find( "//" ) != name.npos || relative.generic_string() != name
        || parent.generic_string().size() > 128 || parent.extension() != ".pretty" || leaf.extension() != ".kicad_mod" )
        return false;
    const auto depth = std::distance( parent.begin(), parent.end() );
    if( depth < 1 || depth > 4 ) return false;
    for( auto it = parent.begin(); it != parent.end(); ++it )
    {
        if( !PcbLibraryName( it->string() ) ) return false;
        if( std::next( it ) != parent.end() && FoldPcbLibraryPath( it->extension().string() ) == ".pretty" ) return false;
    }
    return PcbLibraryName( leaf.stem().string() );
}
}

namespace COPPERPATH_NATIVE::PROJECT_COPY
{
namespace fs = std::filesystem;
using FILES = std::map<std::string, std::string>;
inline constexpr size_t LIMIT = 512 * 1024;

struct FD
{
    explicit FD( int aFd ) : fd( aFd ) {}
    ~FD() { if( fd >= 0 ) close( fd ); }
    FD( const FD& ) = delete;
    FD& operator=( const FD& ) = delete;
    int fd;
};

inline void Require( bool aCondition, const char* aMessage )
{
    if( !aCondition )
        throw std::runtime_error( aMessage );
}

inline bool SameEntry( const struct stat& a, const struct stat& b )
{
    return a.st_dev == b.st_dev && a.st_ino == b.st_ino && a.st_size == b.st_size
           && a.st_mode == b.st_mode && a.st_nlink == b.st_nlink
           && a.st_mtimespec.tv_sec == b.st_mtimespec.tv_sec && a.st_mtimespec.tv_nsec == b.st_mtimespec.tv_nsec
           && a.st_ctimespec.tv_sec == b.st_ctimespec.tv_sec && a.st_ctimespec.tv_nsec == b.st_ctimespec.tv_nsec;
}

inline std::set<std::string> Names( int aDirectory )
{
    // A separate open file description starts each listing at the beginning.
    int fd = openat( aDirectory, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC );
    DIR* list = fd < 0 ? nullptr : fdopendir( fd );
    if( !list && fd >= 0 )
        close( fd );
    Require( list, "Could not inspect the project folder." );
    std::unique_ptr<DIR, decltype( &closedir )> owner( list, closedir );
    std::set<std::string> names;
    errno = 0;
    while( auto* entry = readdir( list ) )
    {
        std::string name( entry->d_name );
        if( name != "." && name != ".." )
            names.insert( name );
        Require( names.size() <= 64, "This copy supports a flat project with up to 64 directory entries." );
        errno = 0;
    }
    Require( errno == 0, "Could not finish inspecting the project folder." );
    return names;
}

inline std::string Read( int aDirectory, const std::string& aName, size_t aLimit = LIMIT )
{
    FD file( openat( aDirectory, aName.c_str(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC ) );
    struct stat before{}, after{}, named{};
    Require( file.fd >= 0 && fstat( file.fd, &before ) == 0 && S_ISREG( before.st_mode )
             && before.st_nlink == 1 && before.st_size >= 0 && size_t( before.st_size ) <= aLimit,
             "A project input is missing, linked or exceeds the copy limit." );
    std::string raw( size_t( before.st_size ), '\0' );
    for( size_t count = 0; count < raw.size(); )
    {
        ssize_t n = read( file.fd, raw.data() + count, raw.size() - count );
        if( n < 0 && errno == EINTR )
            continue;
        Require( n > 0, "A project input changed or could not be read." );
        count += size_t( n );
    }
    Require( fstat( file.fd, &after ) == 0 && fstatat( aDirectory, aName.c_str(), &named, AT_SYMLINK_NOFOLLOW ) == 0
             && SameEntry( before, after ) && SameEntry( before, named ), "A project file changed during the copy." );
    return raw;
}

inline void Write( int aDirectory, const std::string& aName, const std::string& aRaw )
{
    FD file( openat( aDirectory, aName.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600 ) );
    Require( file.fd >= 0, "Could not exclusively create a staged project file." );
    for( size_t count = 0; count < aRaw.size(); )
    {
        ssize_t n = write( file.fd, aRaw.data() + count, aRaw.size() - count );
        if( n < 0 && errno == EINTR )
            continue;
        Require( n > 0, "The staged project file could not be written." );
        count += size_t( n );
    }
    Require( fsync( file.fd ) == 0, "The staged project file could not be synchronized." );
}

inline bool Within( const fs::path& aPath, const fs::path& aRoot )
{
    auto rel = aPath.lexically_relative( aRoot );
    return !rel.empty() && *rel.begin() != "..";
}

inline fs::path Destination( const fs::path& aSource, const fs::path& aChoice )
{
    const auto parent = aChoice.parent_path();
    Require( fs::canonical( aSource ) == aSource && fs::canonical( parent ) == parent
             && aSource.extension() == ".kicad_pcb" && aChoice.filename() == aSource.filename()
             && aSource.stem() != "." && aSource.stem() != ".." && !Within( parent, aSource.parent_path() ),
             "Keep the original board filename and choose another existing folder outside the source project." );
    return parent / aSource.stem();
}

// The pane asks for the containing folder. The saved board and all of its
// siblings must keep their original names. Publish still enforces no-replace.
inline fs::path BoardChoice( const fs::path& source, const fs::path& folder )
{
    const std::string path = folder.string();
    Require( folder.is_absolute() && !std::any_of( path.begin(), path.end(),
                      []( unsigned char c ){ return c < 32 || c == 127; } ),
             "Choose a folder or paste its full path, starting with /." );
    const auto choice = folder / source.filename();
    std::error_code error;
    Require( fs::is_directory( folder, error ) && !error && fs::canonical( folder, error ) == choice.parent_path()
             && !error, "Choose an existing folder directly, without a link or .. in its path." );
    const auto target = Destination( source, choice );
    Require( fs::symlink_status( target ).type() == fs::file_type::not_found,
             "That folder already contains this project name. Choose another folder to keep both copies." );
    return choice;
}

// Only the two installed-era stock prefixes are qualified. Do not interpret
// aliases, relative filenames or arbitrary version tokens as shipped content.
inline fs::path StockModelSuffix( const std::string& aName )
{
    for( std::string_view prefix : { "${KICAD9_3DMODEL_DIR}/", "${KICAD10_3DMODEL_DIR}/" } )
    {
        if( !aName.starts_with( prefix ) )
            continue;
        const std::string rest = aName.substr( prefix.size() );
        const fs::path suffix( rest );
        const auto supported = { ".step", ".stp", ".stpz", ".step.gz", ".stp.gz", ".wrl", ".wrz", ".iges", ".igs" };
        Require( !rest.empty() && rest.find_first_of( "$:\\" ) == std::string::npos
                 && std::none_of( rest.begin(), rest.end(), []( unsigned char c ){ return c < 32 || c == 127; } )
                 && rest.find( "//" ) == std::string::npos && !suffix.is_absolute()
                 && suffix.lexically_normal() == suffix && suffix.has_filename()
                 && suffix.filename() != "." && suffix.filename() != ".."
                 && suffix.parent_path().has_filename() && suffix.parent_path().parent_path().empty()
                 && suffix.parent_path().extension() == ".3dshapes"
                 && std::any_of( supported.begin(), supported.end(), [&]( auto ext ){ return rest.ends_with( ext ); } ),
                 "A 3D model needs a direct filename in a shipped KiCad model library." );
        return suffix;
    }
    throw std::runtime_error( "A footprint uses a local or external 3D model that this project copy cannot preserve." );
}

inline FILES SourceFiles( int aDirectory, const std::string& aStem )
{
    const auto names = Names( aDirectory );
    std::set<std::string> design;
    for( const auto* ext : { ".kicad_pcb", ".kicad_pro", ".kicad_sch", ".kicad_prl", ".kicad_dru" } )
        design.insert( aStem + ext );
    const std::set<std::string> notices{ "LICENSE", "LICENSE.md", "LICENSE.txt", "README", "README.md", "README.txt" };
    const std::set<std::string> incidental{ ".DS_Store", "~" + aStem + ".kicad_pcb.lck", "~" + aStem + ".kicad_pro.lck" };
    FILES files;
    for( const auto& name : names )
    {
        if( incidental.count( name ) )
            continue;
        Require( design.count( name ) || notices.count( name ),
                 "This project has an additional file, library or folder. Use its original workflow to preserve all dependencies." );
        files.emplace( name, Read( aDirectory, name ) );
    }
    for( const auto* ext : { ".kicad_pcb", ".kicad_pro", ".kicad_sch" } )
        Require( files.count( aStem + ext ) && !files.at( aStem + ext ).empty(), "A saved board, project or root schematic is missing." );
    return files;
}

struct SAVED_PROJECT
{
    fs::path project;
    struct stat folder{};
    std::map<std::string, struct stat> members;
};

// Pin the actual files before Publish renames their directory into place.
inline SAVED_PROJECT PinSavedProject( const fs::path& project, int stage, const FILES& files )
{
    SAVED_PROJECT saved{ project, {}, {} };
    Require( project.is_absolute() && project.extension() == ".kicad_pro" && files.contains( project.filename().string() )
             && fstat( stage, &saved.folder ) == 0, "Could not identify the saved project." );
    for( const auto& [name, bytes] : files )
    {
        auto& entry = saved.members[name];
        Require( fstatat( stage, name.c_str(), &entry, AT_SYMLINK_NOFOLLOW ) == 0 && S_ISREG( entry.st_mode )
                 && entry.st_nlink == 1 && entry.st_size >= 0 && size_t( entry.st_size ) == bytes.size(),
                 "A staged project file changed before publication." );
    }
    return saved;
}

inline void VerifySavedProject( const SAVED_PROJECT& saved, const FILES& files )
{
    const fs::path folder = saved.project.parent_path();
    const char* changed = "The saved project was moved, edited or replaced. Check its location before continuing.";
    Require( fs::canonical( saved.project ) == saved.project, changed );
    FD dir( open( folder.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW ) );
    struct stat opened{}, now{};
    Require( dir.fd >= 0 && fstat( dir.fd, &opened ) == 0 && opened.st_dev == saved.folder.st_dev
             && opened.st_ino == saved.folder.st_ino, changed );
    std::set<std::string> expected;
    for( const auto& [name, bytes] : files )
    {
        expected.insert( name );
        Require( Read( dir.fd, name ) == bytes && fstatat( dir.fd, name.c_str(), &now, AT_SYMLINK_NOFOLLOW ) == 0
                 && SameEntry( saved.members.at( name ), now ), changed );
    }
    Require( Names( dir.fd ) == expected, "The saved project gained a file or an editor lock. Check its folder." );
    Require( fs::canonical( saved.project ) == saved.project && lstat( folder.c_str(), &now ) == 0
             && SameEntry( opened, now ) && lstat( saved.project.c_str(), &now ) == 0
             && SameEntry( saved.members.at( saved.project.filename().string() ), now ), changed );
}

// Verify staged bytes and the caller's native readback before one exclusive directory rename.
// On failure, only the newly created private staging directory can contain partial output.
template<typename VERIFY>
inline void Publish( const fs::path& aDestination, const FILES& aFiles, VERIFY aVerify )
{
#ifdef __APPLE__
    const auto parent = aDestination.parent_path();
    Require( fs::canonical( parent ) == parent && !fs::exists( fs::symlink_status( aDestination ) ),
             "The project folder already exists or its destination changed. Choose a different parent folder." );
    FD dest( open( parent.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    struct stat parentID{}, actual{};
    Require( dest.fd >= 0 && fstat( dest.fd, &parentID ) == 0, "Could not open the destination folder." );
    std::string stageName( ".copperpath-project-XXXXXXXX" );
    Require( mkdtempat_np( dest.fd, stageName.data() ) != nullptr, "Could not create private project staging." );
    const auto stage = parent / stageName;
    bool published = false;
    try
    {
        FD output( openat( dest.fd, stageName.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        struct stat identity{};
        Require( output.fd >= 0 && fstat( output.fd, &identity ) == 0 && identity.st_uid == getuid()
                 && !( identity.st_mode & 077 ), "The private staging folder changed." );
        std::set<std::string> expected;
        for( const auto& [name, raw] : aFiles )
        {
            Require( fs::path( name ).filename() == name && name != "." && name != ".." && !name.empty()
                     && raw.size() <= LIMIT, "Invalid staged project member." );
            expected.insert( name );
            Write( output.fd, name, raw );
        }
        if constexpr( std::is_invocable_v<VERIFY&, int, const fs::path&> )
            aVerify( output.fd, stage );
        else
            aVerify( output.fd );
        Require( Names( output.fd ) == expected, "The staged project gained or lost a file." );
        for( const auto& [name, raw] : aFiles )
            Require( Read( output.fd, name ) == raw, "Staged project readback differs from the captured bytes." );
        Require( fsync( output.fd ) == 0 && fstatat( dest.fd, stageName.c_str(), &actual, AT_SYMLINK_NOFOLLOW ) == 0
                 && identity.st_dev == actual.st_dev && identity.st_ino == actual.st_ino
                 && stat( parent.c_str(), &actual ) == 0 && parentID.st_dev == actual.st_dev && parentID.st_ino == actual.st_ino,
                 "The staging or destination folder changed before publication." );
        Require( renameatx_np( dest.fd, stageName.c_str(), dest.fd, aDestination.filename().c_str(), RENAME_EXCL ) == 0,
                 "Could not publish the new project folder exclusively. Choose a fresh destination on a supported volume." );
        published = true;
        Require( fsync( dest.fd ) == 0, "The destination did not confirm the published directory entry." );
    }
    catch( const std::exception& error )
    {
        throw std::runtime_error( std::string( error.what() )
                + ( published ? "\nThe project was published. Inspect this folder before retrying:\n"
                              : "\nThe project was not published. Private staging was retained at:\n" )
                + ( published ? aDestination : stage ).string() );
    }
#else
    throw std::runtime_error( "Exclusive project recovery requires the qualified macOS installation." );
#endif
}
}

#endif // COPPERPATH_PROJECT_FILES_INCLUDED

#if ( !defined( COPPERPATH_PROJECT_COPY_FILES_ONLY ) || defined( COPPERPATH_TEST_SAVED_PCB_REQUEST ) ) && !defined( COPPERPATH_SAVED_PCB_REQUEST_INCLUDED )
#define COPPERPATH_SAVED_PCB_REQUEST_INCLUDED
#include "copperpath_review_gate.h"
#include <nlohmann/json.hpp>

namespace COPPERPATH_NATIVE::PROJECT_COPY
{
inline constexpr char OPEN_SAVED_PCB[] = "open-saved-copy.json";

inline bool HasSavedPcbRequest( int session )
{
    struct stat info{};
    if( fstatat( session, OPEN_SAVED_PCB, &info, AT_SYMLINK_NOFOLLOW ) == 0 )
        return true;
    Require( errno == ENOENT, "Could not check whether this PCB window has already requested a saved copy." );
    return false;
}

inline nlohmann::json SavedCopyTicket( const fs::path& source, const SAVED_PROJECT& copy,
                                        const FILES& captured, const std::string& parent, const std::string& id )
{
    const auto target = copy.project.parent_path() / source.filename();
    nlohmann::json members = nlohmann::json::object();
    for( const auto& [name, bytes] : captured )
    {
        const auto& s = copy.members.at( name );
        members[name] = { { "sha256", Sha256Hex( bytes ) }, { "stat", { s.st_dev, s.st_ino, s.st_mode, s.st_nlink,
                s.st_size, s.st_mtimespec.tv_sec, s.st_mtimespec.tv_nsec, s.st_ctimespec.tv_sec, s.st_ctimespec.tv_nsec } } };
    }
    const nlohmann::json ticket{ { "schema", 1 }, { "id", id }, { "session", parent }, { "source", source.string() },
            { "target", target.string() }, { "folder", { copy.folder.st_dev, copy.folder.st_ino } }, { "members", members } };
    return ticket;
}

// Publish only after the session owner has bound the inputs to this folder.
// The optional Open action is separate. No project sidecar or model request.
inline void RegisterCopyInputs( int directory, const fs::path& session, const fs::path& source,
                                const SAVED_PROJECT& copy, const FILES& captured, const fs::path& stage,
                                const std::string& id )
{
    static unsigned sequence = 0; // One editor, main-thread saves only.
    const auto name = "copy-inputs-" + std::to_string( sequence + 1 );
    const auto request = name + ".json";
    const auto pending = "." + name + "-" + id;
    auto ticket = SavedCopyTicket( source, copy, captured, session.filename().string(), id );
    ticket["stage"] = stage.filename().string();
    const auto bytes = ticket.dump();
    const auto receipt = name + "." + Sha256Hex( bytes );
    const auto held = name + ".held";
    const char* issue = "Could not preserve the reviewed limits. Keep this PCB open. Wait for checks to finish and save in another folder.";
    Require( bytes.size() <= 16 * 1024, issue );
    struct stat marker{};
    Require( fstatat( directory, receipt.c_str(), &marker, AT_SYMLINK_NOFOLLOW ) != 0 && errno == ENOENT, issue );
    Write( directory, pending, bytes );
    Require( renameatx_np( directory, pending.c_str(), directory, request.c_str(), RENAME_EXCL ) == 0, issue );
    ++sequence;
    const auto limit = std::chrono::steady_clock::now() + std::chrono::seconds( 2 );
    while( std::chrono::steady_clock::now() < limit )
    {
        if( fstatat( directory, receipt.c_str(), &marker, AT_SYMLINK_NOFOLLOW ) == 0 )
        {
            Require( S_ISREG( marker.st_mode ) && marker.st_uid == getuid() && marker.st_nlink == 1
                     && !( marker.st_mode & 077 ) && !marker.st_size && Read( directory, request, 16384 ) == bytes, issue );
            return;
        }
        Require( errno == ENOENT && fstatat( directory, held.c_str(), &marker, AT_SYMLINK_NOFOLLOW ) != 0
                 && errno == ENOENT, issue );
        usleep( 10000 );
    }
    throw std::runtime_error( issue );
}

inline void RequestSavedPcb( int directory, const fs::path& session, const fs::path& source,
                             const SAVED_PROJECT& copy, const FILES& captured, const std::string& id )
{
    const auto hex = []( const std::string& s ){ return s.size() == 32 && s.find_first_not_of( "0123456789abcdef" ) == s.npos; };
    const auto parent = session.filename().string();
    struct stat opened{}, named{};
    auto currentSession = [&]{
        return fs::canonical( session ) == session && lstat( session.c_str(), &named ) == 0
               && fstat( directory, &opened ) == 0 && S_ISDIR( opened.st_mode ) && opened.st_uid == getuid()
               && !( opened.st_mode & 077 ) && opened.st_dev == named.st_dev && opened.st_ino == named.st_ino;
    };
    Require( currentSession() && session.parent_path().filename() == "sessions" && hex( parent ) && hex( id ),
             "Could not verify this PCB window's private session." );
    Require( !HasSavedPcbRequest( directory ), "This PCB window already requested a saved copy." );
    const auto original = Read( directory, "session.json", 8192 );
    const auto record = nlohmann::json::parse( original );
    const auto target = copy.project.parent_path() / source.filename();
    Require( source.is_absolute() && fs::canonical( source ) == source && source.extension() == ".kicad_pcb"
             && source.stem() == copy.project.stem() && captured.contains( source.filename().string() )
             && !Within( target, source.parent_path() ) && !Within( target, session.parent_path().parent_path() )
             && record.at( "schema" ) == "copperpath.editor-session/1" && record.at( "editor" ) == "pcbnew"
             && record.at( "document" ) == source.string() && record.at( "session" ) == parent,
             "The saved copy does not belong to this PCB window." );
    const auto ticket = SavedCopyTicket( source, copy, captured, parent, id );
    const auto bytes = ticket.dump();
    Require( bytes.size() <= 16 * 1024, "The saved copy exceeds the editor handoff size limit." );
    const auto pending = ".open-saved-copy-" + id;
    VerifySavedProject( copy, captured );
    Write( directory, pending, bytes );
    VerifySavedProject( copy, captured );
    Require( currentSession() && Read( directory, "session.json", 8192 ) == original
             && Read( directory, pending, 16 * 1024 ) == bytes,
             "The project or private request changed before opening." );
    Require( renameatx_np( directory, pending.c_str(), directory, OPEN_SAVED_PCB, RENAME_EXCL ) == 0,
             "Could not publish the opening request. The saved copy is still available." );
}
}
#endif

#if !defined( COPPERPATH_PROJECT_COPY_FILES_ONLY ) && !defined( COPPERPATH_PCB_PROJECT_COPY_INCLUDED )
#define COPPERPATH_PCB_PROJECT_COPY_INCLUDED
#include "copperpath_pcb_capture.h"
#include <common.h>
#include <confirm.h>
#include <dsnlexer.h>
#include <filename_resolver.h>
#include <io/kicad/kicad_io_utils.h>
#include <project_pcb.h>
#include <settings/common_settings.h>
#include <3d_cache/model_substitution_helpers.h>
#include <wx/button.h>
#include <wx/dialog.h>
#include <wx/dirdlg.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/textctrl.h>
#include <wx/utils.h>

namespace COPPERPATH_NATIVE::PROJECT_COPY
{
inline void CheckSheet( const std::string& aSheet )
{
    DSNLEXER lexer( aSheet );
    Require( lexer.NextTok() == DSN_LEFT && lexer.NextTok() == DSN_SYMBOL && lexer.CurStr() == "kicad_sch",
             "This project copy requires a KiCad root schematic." );
    int depth = 1;
    while( depth )
    {
        int token = lexer.NextTok();
        Require( token != DSN_EOF && depth <= 128, "The root schematic could not be read within its limits." );
        if( token == DSN_RIGHT )
            --depth;
        else if( token == DSN_LEFT )
        {
            ++depth;
            Require( lexer.NextTok() == DSN_SYMBOL, "The root schematic contains an unsupported list." );
            const std::string tag = lexer.CurStr();
            Require( !( depth == 2 && tag == "sheet" ), "A hierarchical schematic needs a complete sheet-tree copy." );
            if( tag == "property" )
            {
                Require( lexer.NextTok() == DSN_STRING, "The root schematic contains an unsupported property." );
                const std::string key = lexer.CurStr();
                if( key == "Sim.Library" || key == "Spice_Lib_File" )
                    Require( lexer.NextTok() == DSN_STRING && lexer.CurStr().empty(),
                             "The schematic uses an external simulation library. Preserve it with the original project." );
            }
        }
    }
    Require( lexer.NextTok() == DSN_EOF, "The root schematic contains additional design data." );
}

inline void CheckMetadata( const fs::path& aBoard, const FILES& aFiles )
{
    const std::string stem = aBoard.stem().string();
    CheckSheet( aFiles.at( stem + ".kicad_sch" ) );
    if( aFiles.count( stem + ".kicad_prl" ) )
        Require( nlohmann::json::parse( aFiles.at( stem + ".kicad_prl" ) ).is_object(), "The local project settings are unreadable." );
    if( aFiles.count( stem + ".kicad_dru" ) )
    {
        DSNLEXER rules( aFiles.at( stem + ".kicad_dru" ) );
        int token = rules.NextTok();
        Require( token == DSN_EOF || ( token == DSN_LEFT && rules.NextTok() == DSN_SYMBOL && rules.CurStr() == "version"
                  && rules.NextTok() == DSN_NUMBER && rules.CurStr() == "1" && rules.NextTok() == DSN_RIGHT
                  && rules.NextTok() == DSN_EOF ), "Custom design rules need a separate verified project-copy workflow." );
    }
    const auto project = nlohmann::json::parse( aFiles.at( stem + ".kicad_pro" ) );
    Require( project.is_object(), "The original project settings are unreadable." );
    for( const auto* key : { "/boards", "/cvpcb/equivalence_files", "/schematic/legacy_lib_dir", "/schematic/legacy_lib_list" } )
    {
        const nlohmann::json::json_pointer ref( key );
        Require( !project.contains( ref ) || project.at( ref ).empty()
                 || ( project.at( ref ).is_string() && project.at( ref ).get<std::string>().empty() ),
                 "Extra board or library dependencies need their original project workflow." );
    }
    const nlohmann::json::json_pointer sheets( "/schematic/top_level_sheets" );
    if( project.contains( sheets ) )
    {
        const auto& rows = project.at( sheets );
        Require( rows.is_array() && ( rows.empty() || ( rows.size() == 1 && rows[0].at( "filename" ) == stem + ".kicad_sch" ) ),
                 "This project names another top-level schematic." );
    }
    for( const auto* key : { "/pcbnew/page_layout_descr_file", "/schematic/page_layout_descr_file" } )
    {
        const nlohmann::json::json_pointer ref( key );
        if( !project.contains( ref ) || project.at( ref ) == "" )
            continue;
        const std::string name = project.at( ref ).get<std::string>();
        // Older projects can name a missing, bare drawing sheet. Preserve that
        // setting and its absence in both locations. An available dependency is never dropped.
        Require( fs::path( name ).filename() == name && name != "." && name != ".."
                 && name.find_first_of( "$:\\" ) == std::string::npos
                 && !fs::exists( fs::symlink_status( aBoard.parent_path() / name ) ),
                 "The project refers to a drawing-sheet dependency that this copy cannot preserve." );
    }
}

inline auto ModelReferences( const BOARD& aBoard )
{
    std::map<std::string, std::vector<std::string>> names;
    for( const FOOTPRINT* fp : aBoard.Footprints() )
        for( const auto& model : fp->Models() )
            names[fp->m_Uuid.AsStdString()].push_back( model.m_Filename.ToStdString( wxConvUTF8 ) );
    return names;
}

inline void CheckModels( const BOARD& aBoard, PROJECT& aProject, const fs::path& aApp,
                         const std::string& aOriginal )
{
    const auto names = ModelReferences( aBoard );
    if( aOriginal.find( "${KICAD9_3DMODEL_DIR}" ) != std::string::npos )
    {
        PCB_IO_KICAD_SEXPR reader;
        std::unique_ptr<BOARD_ITEM> item( reader.Parse( wxString::FromUTF8( aOriginal ) ) );
        const auto* saved = dynamic_cast<const BOARD*>( item.get() );
        Require( saved && ModelReferences( *saved ) == names,
                 "The 3D model references differ from the saved legacy PCB. Review those changes in KiCad before copying." );
    }
    if( names.empty() )
        return;
    const auto stock = aApp / "Contents/Resources/Validation/KiCad.app/Contents/SharedSupport/3dmodels";
    Require( fs::canonical( stock ) == stock, "The installation's 3D model directory changed." );
    auto* resolver = PROJECT_PCB::Get3DFilenameResolver( &aProject );
    Require( resolver, "KiCad could not resolve the installed 3D libraries." );
    std::set<std::string> checked;
    std::map<fs::path, MODEL_SUBSTITUTION::STEP_CATALOG> catalogs;
    for( const auto& [id, references] : names )
    {
        for( const auto& name : references )
        {
            if( !checked.insert( name ).second )
                continue;
            const auto suffix = StockModelSuffix( name );
            const auto expected = stock / suffix;
            const auto reference = wxString::FromUTF8( name );
            const fs::path expanded( ExpandEnvVarSubstitutions( reference, &aProject ).ToStdString( wxConvUTF8 ) );
            Require( expanded.is_absolute() && Within( expanded.lexically_normal(), aApp )
                     && fs::canonical( expanded.parent_path() ) == expected.parent_path()
                     && fs::canonical( expected.parent_path() ) == expected.parent_path()
                     && expanded.filename() == suffix.filename(),
                     "The 3D model variable points outside its shipped library. No project copy was made." );
            const auto resolved = resolver->ResolvePath( reference, aProject.GetProjectPath(), {} );
            if( !resolved.IsEmpty() )
            {
                Require( fs::is_regular_file( expected ) && fs::canonical( expected ) == expected
                         && fs::canonical( fs::path( resolved.ToStdString( wxConvUTF8 ) ) ) == expected,
                         "KiCad resolved the 3D model outside its installed stock location." );
                continue;
            }
            // On 10.0.8 the CLI can resolve a missing stock WRL to a STEP with
            // the same library and filename stem. Never replace the stored URI.
            Require( MODEL_SUBSTITUTION::IsWrlExtension( reference )
                     && !fs::exists( fs::symlink_status( expected ) ) && Pgm().GetCommonSettings()
                     && Pgm().GetCommonSettings()->m_Extra3DSearchDirs.empty(),
                     "A model is unavailable in the installed library. Restore its dependency before copying this project." );
            auto replacement = expected;
            replacement.replace_extension( ".step" );
            Require( fs::is_regular_file( replacement ) && fs::canonical( replacement ) == replacement,
                     "The original 3D reference has no exact STEP sibling in its shipped library." );
            auto [entry, fresh] = catalogs.try_emplace( expected.parent_path() );
            if( fresh )
            {
                // Use the pinned matcher, restricted to this installed library.
                // Never enumerate the project, user's search folders or the rest of the installation.
                size_t count = 0;
                for( const auto& file : fs::directory_iterator( expected.parent_path() ) )
                    Require( ++count <= 4096 && fs::is_regular_file( file.symlink_status() ),
                             "This 3D library needs a flat, bounded stock directory for safe WRL resolution." );
                FILENAME_RESOLVER local;
                SEARCH_PATH stockLibrary;
                stockLibrary.m_Alias = wxS( "CopperpathStockLibrary" );
                stockLibrary.m_Pathvar = wxString::FromUTF8( expected.parent_path().string() );
                Require( local.UpdatePathList( { stockLibrary } ) && local.GetPaths()->size() == 1,
                         "The installed 3D library could not be identified." );
                entry->second.Build( {}, &local );
            }
            const auto match = entry->second.FindMatchFor( reference );
            Require( !match.IsEmpty() && fs::canonical( fs::path( match.ToStdString( wxConvUTF8 ) ) ) == replacement,
                     "KiCad found a different substitute for this 3D reference. No project copy was made." );
        }
    }
}

inline std::string BoardFile( BOARD& aBoard )
{
    // The normal board serializer embeds/clears fonts during saving. Admit only
    // the ordinary no-embedded-font case so it cannot alter the editor's data.
    Require( !aBoard.GetAreFontsEmbedded() && aBoard.GetEmbeddedFiles()->EmbeddedFileMap().empty()
             && aBoard.GroupsSanityCheck().IsEmpty(), "Embedded files or inconsistent board groups need their original project workflow." );
    for( const FOOTPRINT* fp : aBoard.Footprints() )
    {
        Require( !fp->GetAreFontsEmbedded() && fp->EmbeddedFileMap().empty(),
                 "Embedded footprint files need their original project workflow." );
    }
    PCB_IO_KICAD_SEXPR writer;
    STRING_FORMATTER output;
    writer.FormatBoardToFormatter( &output, &aBoard );
    std::string raw = output.GetString();
    KICAD_FORMAT::Prettify( raw );
    Require( !raw.empty() && raw.size() <= LIMIT, "The live PCB exceeds the project-copy limit." );
    return raw;
}

inline bool ProjectCopyRulesMatch( const PCB_EDIT_FRAME& aFrame )
{
    return !LoadedPcbPolicy().routeSettings || LoadedPcbRoutePolicyMatches( aFrame );
}

// This is a discovery hint for a user-facing data transfer. The editor never executes this app.
inline fs::path InstalledRoutingWorkspace()
{
    const fs::path root = fs::path( wxGetHomeDir().ToStdString( wxConvUTF8 ) )
                          / "Applications/Copperpath Routing Workspace";
    const auto launcher = root / ".runs/Copperpath Launcher";
    const auto app = launcher / "Copperpath.app";
    std::error_code ec;
    if( fs::canonical( app, ec ) != app || ec || !fs::is_directory( app, ec ) )
        return {};
    try
    {
        FD dir( open( launcher.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW ) );
        const auto record = nlohmann::json::parse( Read( dir.fd, "install.json", 128 * 1024 ) );
        if( record.at( "native_copy_offer" ) == "copperpath.routing-copy/1"
            && record.at( "checkout" ) == root.string() && record.at( "root" ) == launcher.string() )
            return app;
    }
    catch( const std::exception& ) {} // Saving still works without an installed receiver.
    return {};
}

inline void OfferSavedRoutingCopy( const SAVED_PROJECT& copy, const FILES& captured, const fs::path& session )
{
    VerifySavedProject( copy, captured );
    const fs::path& project = copy.project;
    nlohmann::json hashes = nlohmann::json::object();
    for( const auto& [name, bytes] : captured )
        hashes[name] = Sha256Hex( bytes );

    const auto state = session.parent_path().parent_path();
    const auto expected = fs::path( wxGetHomeDir().ToStdString( wxConvUTF8 ) )
                          / "Library/Application Support/Copperpath Editors";
    Require( state == expected && fs::canonical( state ) == state, "Could not identify the private native workspace." );
    FD dir( open( state.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    struct stat directory{}, prior{}, now{};
    Require( dir.fd >= 0 && fstat( dir.fd, &directory ) == 0 && directory.st_uid == getuid()
             && !( directory.st_mode & 077 ), "The saved workspace address needs a private user folder." );
    constexpr auto target = "routing-copy.json";
    const bool existing = fstatat( dir.fd, target, &prior, AT_SYMLINK_NOFOLLOW ) == 0;
    if( existing )
    {
        Require( S_ISREG( prior.st_mode ) && prior.st_uid == getuid() && !( prior.st_mode & 077 ),
                 "The previous routing offer is outside the private workspace." );
        const auto previous = nlohmann::json::parse( Read( dir.fd, target, 8192 ) );
        const auto hex = []( const nlohmann::json& value, size_t size ){
            if( !value.is_string() ) return false;
            const auto& s = value.get_ref<const std::string&>();
            return s.size() == size && s.find_first_not_of( "0123456789abcdef" ) == std::string::npos;
        };
        Require( previous.is_object() && previous.size() == 4 && previous.at( "schema" ) == "copperpath.routing-copy/1"
                 && previous.at( "project" ).is_string()
                 && fs::path( previous.at( "project" ).get<std::string>() ).is_absolute()
                 && fs::path( previous.at( "project" ).get<std::string>() ).extension() == ".kicad_pro"
                 && hex( previous.at( "id" ), 32 ) && hex( previous.at( "files_sha256" ), 64 ),
                 "The previous routing offer could not be identified. The saved project is still available." );
    }
    else
        Require( errno == ENOENT, "Could not inspect the previous routing offer." );
    const auto id = Sha256Hex( KIID().AsString().ToStdString() ).substr( 0, 32 );
    const auto temporary = ".routing-copy-" + id;
    const nlohmann::json offer{ { "schema", "copperpath.routing-copy/1" }, { "id", id },
                                { "project", project.string() }, { "files_sha256", Sha256Hex( hashes.dump() ) } };
    Require( offer.dump().size() <= 8192, "The saved project address exceeds the routing workspace limit." );
    Write( dir.fd, temporary, offer.dump() );
    Require( Read( dir.fd, temporary, 8192 ) == offer.dump(), "Could not verify the private routing offer." );
    if( existing )
    {
        Require( fstatat( dir.fd, target, &now, AT_SYMLINK_NOFOLLOW ) == 0 && SameEntry( prior, now )
                 && renameat( dir.fd, temporary.c_str(), dir.fd, target ) == 0,
                 "The previous routing offer changed. The saved project is still available." );
    }
    else
        Require( renameatx_np( dir.fd, temporary.c_str(), dir.fd, target, RENAME_EXCL ) == 0,
                 "Another routing offer arrived first. The saved project is still available." );
    Require( fsync( dir.fd ) == 0 && Read( dir.fd, target, 8192 ) == offer.dump(),
             "Could not confirm the routing offer. Open the saved copy directly in the routing workspace." );
}

inline bool RevealInFinder( const fs::path& target )
{
    const std::wstring path = wxString::FromUTF8( target.string() ).ToStdWstring();
    const wchar_t* args[] = { L"/usr/bin/open", L"-R", path.c_str(), nullptr };
    return wxExecute( args, wxEXEC_ASYNC ) > 0;
}

inline void ShowSavedPcbCopy( PCB_EDIT_FRAME& frame, const SAVED_PROJECT& copy, const FILES& captured,
                              const fs::path& session, int sessionDir, const fs::path& source, bool carriesLimits )
{
    const wxString address = wxString::FromUTF8( copy.project.string() );
    const auto workspace = InstalledRoutingWorkspace();
    wxString capability;
    const bool supervised = wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_COPY_HANDOFF" ), &capability ) && capability == wxS( "1" )
                            && session.parent_path() == fs::path( wxGetHomeDir().ToStdString( wxConvUTF8 ) )
                                                        / "Library/Application Support/Copperpath Editors/sessions";
    bool canOpen = false;
    wxDialog saved( &frame, wxID_ANY, wxS( "Saved PCB project" ) );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    auto* note = new wxStaticText( &saved, wxID_ANY, wxEmptyString );
    wxString message = wxS( "Your editable project copy is ready." );
    if( carriesLimits )
        message += wxS( " Reviewed limits are saved on this Mac for this folder. Before closing, check that the reviewed part is placed and its value matches the schematic." );
    if( supervised )
    {
        try
        {
            canOpen = !HasSavedPcbRequest( sessionDir );
            if( canOpen )
                message += wxS( " Open it in a new PCB Editor with its own Undo history and fresh checks. This window and its Undo history stay open." );
            else
            {
                wxString prior = wxS( " This window has already requested a saved PCB." );
                struct stat status{};
                if( fstatat( sessionDir, "open-saved-copy-status.json", &status, AT_SYMLINK_NOFOLLOW ) == 0 )
                {
                    const auto request = nlohmann::json::parse( Read( sessionDir, OPEN_SAVED_PCB, 16 * 1024 ) );
                    const auto reply = nlohmann::json::parse( Read( sessionDir, "open-saved-copy-status.json", 2048 ) );
                    if( request.at( "id" ) == reply.at( "id" ) && reply.at( "status" ) == "opened" )
                        prior = wxS( " This window has already opened a saved PCB." );
                    else if( request.at( "id" ) == reply.at( "id" ) && reply.at( "status" ) == "refused" )
                        prior = wxS( " The earlier request to open a saved PCB was declined." );
                }
                message += prior;
            }
        }
        catch( const std::exception& ) { message += wxS( " The direct opening action is unavailable in this window." ); }
    }
    if( !workspace.empty() )
        message += wxS( " To use Freerouting, offer this copy to the routing workspace, then open the app shown in Finder." );
    if( carriesLimits && !workspace.empty() )
        message += wxS( " The routing workspace does not check these limits." );
    note->SetLabelText( message + wxS( "\n\n" ) + address );
    note->Wrap( saved.FromDIP( 480 ) );
    const int pad = saved.FromDIP( 12 );
    layout->Add( note, 0, wxEXPAND | wxALL, pad );
    auto* buttons = new wxBoxSizer( wxHORIZONTAL );
    if( !workspace.empty() )
        buttons->Add( new wxButton( &saved, wxID_NO, wxS( "Use in routing workspace" ) ), 0, wxRIGHT, pad );
    buttons->Add( new wxButton( &saved, wxID_YES, wxS( "Show saved project in Finder" ) ) );
    layout->Add( buttons, 0, wxALIGN_RIGHT | wxLEFT | wxRIGHT | wxBOTTOM, pad );
    auto* primary = new wxBoxSizer( wxHORIZONTAL );
    if( canOpen )
        primary->Add( new wxButton( &saved, wxID_OPEN, wxS( "Open saved PCB in Copperpath" ) ), 0, wxRIGHT, pad );
    auto* done = new wxButton( &saved, wxID_CANCEL, wxS( "Done" ) );
    primary->Add( done );
    layout->Add( primary, 0, wxALIGN_RIGHT | wxLEFT | wxRIGHT | wxBOTTOM, pad );
    saved.SetSizerAndFit( layout );
    saved.SetAffirmativeId( wxID_CANCEL );
    saved.SetEscapeId( wxID_CANCEL );
    done->SetDefault();
    done->SetFocus();
    saved.Bind( wxEVT_BUTTON, [&saved]( wxCommandEvent& event ){ saved.EndModal( event.GetId() ); } );
    const int choice = saved.ShowModal();
    if( choice != wxID_YES && ( workspace.empty() || choice != wxID_NO ) && ( !canOpen || choice != wxID_OPEN ) )
        return;
    try
    {
        if( choice == wxID_OPEN )
        {
            const auto id = Sha256Hex( KIID().AsString().ToStdString() ).substr( 0, 32 );
            RequestSavedPcb( sessionDir, session, source, copy, captured, id );
            pendingSavedPcbRequest = { session.string(), id };
        }
        else if( choice == wxID_YES )
        {
            VerifySavedProject( copy, captured );
            if( !RevealInFinder( copy.project ) )
                DisplayError( &frame, wxS( "Finder could not show the saved project.\n\n" ) + address );
        }
        else
        {
            OfferSavedRoutingCopy( copy, captured, session );
            if( !RevealInFinder( workspace ) )
                DisplayInfoMessage( &frame, wxS( "Your copy is ready. Open the optional Copperpath routing workspace to review it." ) );
        }
    }
    catch( const std::exception& error )
    {
        DisplayError( &frame, wxS( "The editable project was saved.\n\n" )
                              + wxString::FromUTF8( error.what() ) + wxS( "\n\n" ) + address );
    }
}
}

namespace COPPERPATH_NATIVE
{
// A routed copy uses the exact stock-checked file. The callback repeats
// editor identity, complete route replay and evidence checks before publish.
struct SURFACE_OUTPUT
{
    const std::string& bytes;
    std::function<bool()> current;
};

inline bool SavePcbReferenceProjectCopy( PCB_EDIT_FRAME& aFrame, const wxString& aChosenFile, bool aHeadless,
                                         const SURFACE_OUTPUT* aRoute = nullptr )
{
    using namespace PROJECT_COPY;
    try
    {
        wxString original, sessionPath, runtimePath;
        BOARD* board = aFrame.GetBoard();
        Require( IsPcbReferenceTask() && board && wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &original )
                 && original == aFrame.Prj().AbsolutePath( board->GetFileName() )
                 && wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &sessionPath )
                 && wxGetEnv( wxS( "COPPERPATH_NATIVE_RUNTIME" ), &runtimePath ) && LivePcbPolicyMatches( aFrame )
                 && ProjectCopyRulesMatch( aFrame ),
                 "The project, drawing sheet or design rules changed. Restore the saved settings or reopen the project before copying." );
        const fs::path source( original.ToStdString( wxConvUTF8 ) );
        const fs::path session( sessionPath.ToStdString( wxConvUTF8 ) );
        const fs::path app = fs::path( runtimePath.ToStdString( wxConvUTF8 ) ).parent_path().parent_path().parent_path();
        const fs::path destination = Destination( source, fs::path( aChosenFile.ToStdString( wxConvUTF8 ) ) );
        Require( fs::canonical( session ) == session && !Within( destination, session.parent_path().parent_path() )
                 && !Within( destination, app ), "Choose a destination outside the application and its private sessions." );
        FD sessionDir( open( session.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        FD sourceDir( open( source.parent_path().c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        const auto record = Read( sessionDir.fd, "session.json", 8192 );
        const auto opened = nlohmann::json::parse( record );
        Require( opened.at( "schema" ) == "copperpath.editor-session/1" && opened.at( "editor" ) == "pcbnew"
                 && opened.at( "session" ) == session.filename().string() && opened.at( "document" ) == source.string(),
                 "The open design is outside this captured session." );
        const auto& pins = opened.at( "saved_sha256" );
        const std::string stem = source.stem().string();
        const FILES originals = SourceFiles( sourceDir.fd, stem );
        Require( PcbProjectDigests( original ) == pins, "The saved project changed since opening." );
        for( const auto& [name, raw] : originals )
        {
            if( name.starts_with( stem + ".kicad_" ) )
                Require( pins.at( name ) == Sha256Hex( raw ), "The saved project files changed since opening." );
        }
        CheckMetadata( source, originals );
        const std::string live = SerializePcb( *board );
        Require( !live.empty() && live.size() <= LIMIT, "The open board exceeds the project-copy limit." );
        FILES files = originals;
        const auto name = source.filename().string();
        CheckModels( *board, aFrame.Prj(), app, originals.at( name ) );
        files.at( name ) = BoardFile( *board );
        if( aRoute )
        {
            Require( !aHeadless && aRoute->current && !aRoute->bytes.empty() && aRoute->bytes.size() <= LIMIT
                     && aRoute->current(), "The routed preview changed. Review the surface route again." );
            files.at( name ) = aRoute->bytes;
        }
        const bool carry = wxGetEnv( wxS( "COPPERPATH_NATIVE_REGISTER_COPY_INPUTS" ), nullptr )
                           || wxGetEnv( wxS( "COPPERPATH_NATIVE_GAIN_SHA256" ), nullptr );
        SAVED_PROJECT copy;
        Publish( destination, files, [&]( int staged, const fs::path& stage ){
            const auto onDisk = Read( staged, name );
            PCB_IO_KICAD_SEXPR reader;
            std::unique_ptr<BOARD_ITEM> item( reader.Parse( wxString::FromUTF8( onDisk ) ) );
            auto* reread = dynamic_cast<BOARD*>( item.get() );
            Require( reread && ModelReferences( *reread ) == ModelReferences( *board )
                     && ( aRoute ? onDisk == aRoute->bytes && aRoute->current()
                                 : SameDetachedPcb( SerializePcb( *reread ), live ) ),
                     "KiCad could not reproduce the complete live PCB and its model references from the staged copy." );
            Require( aFrame.GetBoard() == board && SerializePcb( *board ) == live && LivePcbPolicyMatches( aFrame )
                     && ProjectCopyRulesMatch( aFrame )
                     && PcbProjectDigests( original ) == pins && SourceFiles( sourceDir.fd, stem ) == originals
                     && Read( sessionDir.fd, "session.json", 8192 ) == record,
                     "The board, original files, drawing sheet or project rules changed before publication." );
            if( !aHeadless || carry )
                copy = PinSavedProject( destination / ( stem + ".kicad_pro" ), staged, files );
            if( carry )
            {
                RegisterCopyInputs( sessionDir.fd, session, source, copy, files, stage,
                                    Sha256Hex( KIID().AsString().ToStdString() ).substr( 0, 32 ) );
                Require( aFrame.GetBoard() == board && SerializePcb( *board ) == live && LivePcbPolicyMatches( aFrame )
                         && ProjectCopyRulesMatch( aFrame ) && PcbProjectDigests( original ) == pins
                         && SourceFiles( sourceDir.fd, stem ) == originals && ( !aRoute || aRoute->current() )
                         && Read( sessionDir.fd, "session.json", 8192 ) == record,
                         "The current PCB or source changed while preserving the reviewed limits." );
            }
        } );
        if( !aHeadless )
            ShowSavedPcbCopy( aFrame, copy, files, session, sessionDir.fd, source, carry );
        return true;
    }
    catch( const std::exception& error )
    {
        if( !aHeadless )
            DisplayError( &aFrame, wxString::FromUTF8( error.what() ) );
        return false;
    }
}

// The editor's normal Save a Copy command asks for a filename, which cannot
// actually change for a project copy. Keep that command available in File.
inline void ChoosePcbProjectCopy( PCB_EDIT_FRAME& frame, const std::function<void()>& ordinarySave )
{
    using namespace PROJECT_COPY;
    if( !IsPcbReferenceTask() || !wxGetEnv( wxS( "COPPERPATH_NATIVE_INSPECT_SOURCE" ), nullptr ) )
    {
        ordinarySave();
        return;
    }

    try
    {
        BOARD* board = frame.GetBoard();
        wxString original;
        Require( board && wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &original )
                 && original == frame.Prj().AbsolutePath( board->GetFileName() ),
                 "Reopen this project to check which board to save." );
        const fs::path source( original.ToStdString( wxConvUTF8 ) );
        const auto live = SerializePcb( *board );
        const auto project = PcbProjectDigests( original );
        wxDialog panel( &frame, wxID_ANY, wxS( "Save project copy" ) );
        const int gap = panel.FromDIP( 12 );
        const int width = panel.FromDIP( 460 );
        auto* layout = new wxBoxSizer( wxVERTICAL );
        auto* heading = new wxStaticText( &panel, wxID_ANY, wxEmptyString );
        heading->SetLabelText( wxS( "Create a new “" ) + wxString::FromUTF8( source.stem().string() ) + wxS( "” folder" ) );
        heading->SetFont( heading->GetFont().Bold() );
        heading->Wrap( width );
        layout->Add( heading, 0, wxALL, gap );
        auto* description = new wxStaticText( &panel, wxID_ANY,
                wxS( "Save this board and its project files together. The original stays unchanged." ) );
        description->Wrap( width );
        layout->Add( description, 0, wxLEFT | wxRIGHT | wxBOTTOM, gap );
        auto* row = new wxBoxSizer( wxHORIZONTAL );
        auto* folder = new wxTextCtrl( &panel, wxID_ANY, wxEmptyString, wxDefaultPosition,
                                      wxSize( panel.FromDIP( 308 ), -1 ) );
        folder->SetName( wxS( "Destination folder" ) );
        folder->SetHint( wxS( "Paste a folder path or choose a folder" ) );
        auto* browse = new wxButton( &panel, wxID_ANY, wxS( "Choose folder…" ) );
        row->Add( folder, 1, wxALIGN_CENTER_VERTICAL | wxRIGHT, gap / 2 );
        row->Add( browse, 0, wxALIGN_CENTER_VERTICAL );
        layout->Add( row, 0, wxEXPAND | wxLEFT | wxRIGHT, gap );
        auto* note = new wxStaticText( &panel, wxID_ANY, wxEmptyString );
        layout->Add( note, 0, wxLEFT | wxTOP | wxRIGHT, gap );
        auto* actions = new wxStdDialogButtonSizer();
        auto* save = new wxButton( &panel, wxID_SAVE );
        save->Disable();
        actions->AddButton( save );
        actions->AddButton( new wxButton( &panel, wxID_CANCEL ) );
        actions->Realize();
        layout->Add( actions, 0, wxEXPAND | wxALL, gap );
        panel.SetSizerAndFit( layout );
        panel.CentreOnParent();
        folder->Bind( wxEVT_TEXT, [folder, save, note, &panel]( wxCommandEvent& ){
            save->Enable( !folder->IsEmpty() );
            note->SetLabelText( {} );
            panel.Layout();
        } );
        browse->Bind( wxEVT_BUTTON, [&]( wxCommandEvent& ){
            wxDirDialog choose( &panel, wxS( "Choose where to create the project folder" ),
                                wxEmptyString, wxDD_DEFAULT_STYLE | wxDD_DIR_MUST_EXIST );
            if( choose.ShowModal() == wxID_OK ) folder->SetValue( choose.GetPath() );
        } );
        fs::path selected;
        save->Bind( wxEVT_BUTTON, [&]( wxCommandEvent& ){
            try
            {
                selected = BoardChoice( source, folder->GetValue().ToStdString( wxConvUTF8 ) );
                panel.EndModal( wxID_SAVE );
            }
            catch( const std::exception& e )
            {
                note->SetLabelText( wxString::FromUTF8( e.what() ) );
                note->Wrap( width );
                panel.Fit();
                folder->SetFocus();
            }
        } );
        folder->SetFocus();
        if( panel.ShowModal() != wxID_SAVE || selected.empty() ) return;
        Require( frame.GetBoard() == board && SerializePcb( *board ) == live
                 && PcbProjectDigests( original ) == project,
                 "The board or project files changed. Check the current design before saving again." );
        SavePcbReferenceProjectCopy( frame, wxString::FromUTF8( selected.string() ), false );
    }
    catch( const std::exception& e )
    {
        DisplayError( &frame, wxString::FromUTF8( e.what() ) );
    }
}
}
#endif
